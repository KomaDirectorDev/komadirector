/**
 * For what the page asks for by itself as a project is opened: the core can refuse it because the switch
 * is not over. These give that refusal and hold the answer of the switch, so nothing depends on how fast either is.
 */
import path from "node:path";
import type { Page } from "playwright-core";
import { type Env, fetchRoute, watchProjectSwitch } from "./harness.ts";

type WithDriver = { __komaDirectorMockDriver: { clickMenu(command: string): void; stubOpenDialog(paths: string[]): void } };

/** The core's reason for a request that came during a switch. */
export const SWITCH_REASON = "the open project is being switched; this request was not run";
/** Longer than the first waits of `askAfterSwitch` in ui/src/core/afterSwitch.ts, for what must not happen. */
export const QUIET_MS = 1_000;
/** How long the core may take to answer Open. */
const ANSWER_MS = 15_000;

/** Waits until the page shows the project in `folder`. */
export const showsProject = (page: Page, folder: string) =>
  page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor({ timeout: 10_000 });

/** The core's answer to a request that came during a switch. */
export const switchRefusal = (env: Env) => ({
  status: 409, contentType: "application/json", headers: { "Access-Control-Allow-Origin": env.origin },
  body: JSON.stringify({ error: { type: "ProjectChangedError", message: SWITCH_REASON } }),
});

/** Refuses the first `times` POSTs to `route` as the core does during a switch; the body of every one, in order. */
export async function refuseForSwitch(page: Page, env: Env, route: string, times: number): Promise<unknown[]> {
  const asked: unknown[] = [];
  await page.route(`**${route}`, async (held) => {
    if (held.request().method() !== "POST") return held.fallback();
    asked.push(held.request().postDataJSON());
    if (asked.length > times) return held.fallback();
    await held.fulfill(switchRefusal(env));
  });
  return asked;
}

/**
 * Opens `folder` from the page and holds the core's answer, until a POST to `route` was refused: the project shows, and
 * for the page the switch is not over. For the core it is: its event shows the project earlier, and until it has
 * answered it refuses changes itself. Returns what ends the switch; `releasers` gets what releases the answer.
 */
export async function openHeld(page: Page, folder: string, route: string, releasers: (() => void)[]): Promise<() => Promise<void>> {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  releasers.push(release);
  let coreAnswered!: () => void;
  const answered = new Promise<void>((resolve) => (coreAnswered = resolve));
  await page.route("**/project/open", async (held) => {
    const response = await fetchRoute(held);
    coreAnswered();
    await gate;
    await held.fulfill({ response });
  }, { times: 1 });
  const finished = watchProjectSwitch(page, "open");
  const refused = page.waitForResponse((r) => r.request().method() === "POST" && new URL(r.url()).pathname === route && r.status() === 409);
  await page.evaluate((target) => {
    const driver = (globalThis as unknown as WithDriver).__komaDirectorMockDriver;
    driver.stubOpenDialog([target]);
    driver.clickMenu("project.open");
  }, folder);
  await refused;
  await showsProject(page, folder);
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error(`waited ${ANSWER_MS} ms for the core to answer POST /project/open`)), ANSWER_MS);
  });
  await Promise.race([answered, late]).finally(() => clearTimeout(timer));
  return async () => {
    release();
    await finished();
  };
}
