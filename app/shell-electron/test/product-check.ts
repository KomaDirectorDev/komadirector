// Does the app still work as users run it, with its windows put together by the GPU? The Electron suites and the
// packaged app's smoke test start it with --disable-gpu-compositing, because an app whose GPU process goes away while it
// starts can freeze for good. So `ci.yml` runs this at the end of every nightly and full manual run:
//
//   node test/product-check.ts
//
// It starts and quits the built app STARTS times without a debugger (start-check.ts, `plain`), and beside that opens,
// edits, saves and quits once through Playwright (`flowOnce`). A start that the start check or the start watch
// (app-record.ts) calls frozen is counted and gives a warning, also when only the line "core starting" is missing from
// its log (`frozenWithoutLine`). Anything else that goes wrong makes this fail.
// Like the start check it refuses to run where a window could reach a screen.
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import { followingClient } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { clickMenu, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { waitForQuit } from "./app-quit.ts";
import { type Compositing, appState, killApp, missingFrames } from "./app-record.ts";
import { type Launched, launch } from "./launch.ts";
import { type Start, hasNoScreen, headline, startOnce } from "./start-check.ts";

/**
 * How many plain starts. In the four tries of run 51676823607, 84, 5, 31 and 11 of 100 starts froze. With 12, at least
 * one gets through 7 times in 8 even at 84 %, and at least one freeze is seen 3 times in 4 at 11 %. Three rounds are
 * also what fits: a frozen start takes 70 to 80 s with its record and the 20 s it is watched after that (an estimate
 * from the limits in start-check.ts), and three of those end before HARD_LIMIT_MS.
 */
const STARTS = 12;
/** With the flow beside them five apps at a time, one fewer than the Electron suites start. */
const PARALLEL = 4;
/** The flow is tried again only after a freeze. */
const FLOW_TRIES = 4;
/** No start begins later than this. */
const LAST_START_MS = 180_000;
/** The whole check: what still runs then counts as a failure, because nobody knows what is wrong with it. */
const HARD_LIMIT_MS = 300_000;
/** One try of the flow. */
const FLOW_LIMIT_MS = 120_000;
/** How long a process may take to go away after its quit is over; Windows can need over a minute (app-quit.ts). */
const GONE_MS = 75_000;

/** One try of the flow. `frozen`: the start watch said so before the core was ready. `step`: how far it came. */
export interface FlowTry {
  outcome: "passed" | "frozen" | "failed";
  step: string;
}

/** What the check has seen so far. */
export interface ProductResults {
  /** How many plain starts were meant to run. */
  planned: number;
  starts: readonly Start[];
  flows: readonly FlowTry[];
  /** The time was over while something still ran. */
  cutOff?: boolean;
}

/** `failures` make the run red; `warnings` do not. `table`: the counts, in Markdown. */
export interface Verdict {
  failures: string[];
  warnings: string[];
  table: string;
}

/** Judges the results: only a start that was found frozen is excused. */
export function judge({ planned, starts, flows, cutOff = false }: ProductResults): Verdict {
  const failures: string[] = [];
  const warnings: string[] = [];
  const good = starts.filter((s) => s.outcome === "ready" && !s.killed && !s.died);
  const frozen = starts.filter((s) => s.outcome === "frozen");
  for (const start of starts) {
    if (good.includes(start) || frozen.includes(start)) continue;
    const after = start.died ? ", then it ended by itself" : start.killed ? ", then it did not quit" : "";
    failures.push(`a start went wrong: ${headline(start, `${start.outcome ?? "not settled"}${after}`)}`);
  }
  const passed = flows.filter((f) => f.outcome === "passed");
  const stuck = flows.filter((f) => f.outcome === "frozen");
  for (const flow of flows) if (flow.outcome === "failed") failures.push(`open, edit, save and quit failed at "${flow.step}"`);
  if (cutOff) failures.push(`not everything was over after ${HARD_LIMIT_MS / 60_000} min`);
  if (!starts.length || !flows.length) failures.push(`${starts.length ? "the flow" : "no plain start"} has no result`);

  const freezes = frozen.length + stuck.length;
  if (freezes) warnings.push(`${freezes} of ${starts.length + flows.length} starts with the product's compositing froze`);
  if (starts.length < planned) warnings.push(`only ${starts.length} of ${planned} plain starts have a result: the time was over`);
  if (!good.length && !passed.length) warnings.push("the product setting was NOT checked: no start got through");
  else if (!passed.length) warnings.push("open, edit, save and quit was NOT checked with the product setting");
  const row = (name: string, all: number, ok: number, froze: number): string => `| ${name} | ${all} | ${ok} | ${froze} | ${all - ok - froze} |`;
  const table = [
    "| product's compositing | starts | got through | frozen | went wrong otherwise |",
    "|---|--:|--:|--:|--:|",
    row("start and quit, no debugger", starts.length, good.length, frozen.length),
    row("open, edit, save, quit", flows.length, passed.length, stuck.length),
  ].join("\n");
  return { failures, warnings, table };
}

/** Opens a saved project in a launched app, changes and saves it, and quits. `step` is told what comes next. */
async function drive(shell: Launched, work: string, step: (name: string) => void): Promise<void> {
  const { app, page } = shell;
  const saved = path.join(work, "ep01");
  const text = "she looks up";
  const twoCuts = () => page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();

  step("core ready");
  // Longer than the start watch needs to find a freeze.
  await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 45_000 });
  await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor();
  step("make a project");
  await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "panel"));
  await page.getByTestId("workspace-arrange").click();
  await page.getByTestId("import-files").first().click();
  await twoCuts();
  await stubSaveDialog(app, saved);
  await page.getByTestId("save-as").click();
  await page.getByTestId("project-name").filter({ hasText: /^ep01$/ }).waitFor();
  await projectSwitch(page, "close", () => clickMenu(app, "project.close"));
  await page.getByTestId("no-project").waitFor();

  step("open");
  await stubOpenDialog(app, [saved]);
  await projectSwitch(page, "open", () => clickMenu(app, "project.open"));
  await page.getByTestId("project-name").filter({ hasText: /^ep01$/ }).waitFor();
  await page.getByTestId("workspace-arrange").click();
  await twoCuts();
  await page.locator('[data-testid=cut-cell][data-index="0"] img').evaluate((img: HTMLImageElement) => img.decode());
  assert.equal(await missingFrames(page), null, "the page draws");

  step("edit");
  await page.getByTestId("workspace-fill").click();
  await page.getByTestId("fill-advanced-toggle").click();
  const endpoint = await page.evaluate(async () => {
    const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> } };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });
  assert.ok(endpoint);
  const client = followingClient(endpoint);
  // Fill classifies the gap with a job of its own first.
  await until(async () => (await call(client.api.GET("/project"))).project.gaps[0]?.gapClass ?? null, (c) => c !== null, "the gap's class");
  await until(async () => (await call(client.api.GET("/jobs"))).jobs, (jobs) => jobs.every((j) => j.state === "succeeded"), "the job to end");
  await page.getByTestId("gap-prompt").fill(text);

  step("save");
  await clickMenu(app, "project.save");
  await page.getByTestId("save-notice").filter({ hasText: /^Saved\./ }).waitFor();
  assert.ok((await readFile(path.join(saved, "project.json"), "utf8")).includes(text), "the change is in project.json");

  step("quit");
  const child = app.process();
  const exited = new Promise<void>((resolve) => {
    if (child.exitCode !== null || child.signalCode !== null) resolve();
    else child.once("exit", () => resolve());
  });
  const asked = (await shell.shellLog()).length;
  await app.evaluate(({ app: electronApp }) => electronApp.quit()).catch(() => undefined); // it may go before it answers
  await waitForQuit({ shellLog: shell.shellLog, state: shell.state, exited }, asked, { gone: GONE_MS });
}

/**
 * Starts the app once with `compositing` and opens, edits, saves and quits. Never rejects because of the app: what went
 * wrong is in the output, and an app that still runs then is recorded and killed. `preload`, `executable`: as for `launch()`.
 */
export async function flowOnce(compositing: Compositing, options: { preload?: string; executable?: string } = {}): Promise<FlowTry> {
  const work = await mkdtemp(path.join(tmpdir(), "komadirector-product-check-"));
  const userData = path.join(work, "profile");
  await mkdir(userData);
  const began = Date.now();
  let step = "start";
  let frozen = false;
  let froze = (): void => undefined;
  const freeze = new Promise<void>((resolve) => (froze = resolve));
  const launched = launch({}, {
    ...options,
    userData,
    compositing,
    frozen: () => {
      frozen = true;
      froze();
    },
  });
  const driven = launched.then((shell) => drive(shell, work, (name) => (step = name)));
  const timer = new AbortController();
  let outcome: FlowTry["outcome"] = "failed";
  try {
    // A frozen app is not waited for any longer: launch() itself may never return then.
    const end = await Promise.race([driven.then(() => "passed" as const), freeze.then(() => "frozen" as const), sleep(FLOW_LIMIT_MS, "late" as const, { signal: timer.signal })]);
    if (end === "late") console.log(`flow: given up at "${step}" after ${FLOW_LIMIT_MS / 1000} s`);
    else outcome = end;
  } catch (error) {
    if (frozen) outcome = "frozen"; // launch() found out while it gave up
    else console.error(`flow: failed at "${step}":`, error);
  } finally {
    timer.abort();
  }
  const result = { outcome, step }; // before the clean-up lets a step go on
  try {
    if (outcome !== "passed") {
      console.log(`::group::flow: ${outcome} at "${step}"\n${await appState(userData, began)}\n::endgroup::`);
      await killApp(userData, began);
    }
    await Promise.race([launched.then((shell) => shell.close()).catch(() => undefined), sleep(10_000)]);
  } finally {
    await rm(work, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => undefined);
  }
  return result;
}

async function main(): Promise<void> {
  if (!(await hasNoScreen())) throw new Error("product-check runs only as a Windows service (the CI runner), where no window can reach a screen");
  const starts: Start[] = [];
  const flows: FlowTry[] = [];
  const began = Date.now();
  const mayStart = (): boolean => Date.now() - began < LAST_START_MS;
  /** Writes the counts to the step summary, in place of the ones before, so a check that is cut off has them too. */
  const save = (state: string, cutOff = false): Verdict => {
    const verdict = judge({ planned: STARTS, starts, flows, cutOff });
    const lines = state === "Done" || cutOff ? [...verdict.failures.map((f) => `- Failed: ${f}.`), ...verdict.warnings.map((w) => `- ${w}.`)] : [];
    const text = `${state}, after ${Math.round((Date.now() - began) / 1000)} s:\n\n${verdict.table}\n\n${lines.join("\n")}\n`;
    if (process.env.GITHUB_STEP_SUMMARY) writeFileSync(process.env.GITHUB_STEP_SUMMARY, `### App starts with the product's compositing\n\n${text}`); // this step's own file
    console.log(text);
    return verdict;
  };
  console.log(`product check: ${STARTS} plain starts, ${PARALLEL} at a time, and one flow beside them`);
  let next = 0;
  const plain = Array.from({ length: PARALLEL }, async () => {
    while (next < STARTS && mayStart()) {
      next += 1;
      starts.push(await startOnce("plain", { goneMs: GONE_MS, lostLine: true }));
      save("So far");
    }
  });
  const flow = (async () => {
    while (flows.length < FLOW_TRIES && mayStart()) {
      flows.push(await flowOnce("product"));
      save("So far");
      if (flows.at(-1)!.outcome !== "frozen") return;
    }
  })();
  const cutOff = (await Promise.race([Promise.all([...plain, flow]).then(() => "done"), sleep(HARD_LIMIT_MS, "late")])) === "late";
  const { failures, warnings } = save(cutOff ? "Cut off" : "Done", cutOff);
  for (const warning of warnings) console.log(`::warning::${warning}`);
  for (const failure of failures) console.log(`::error::${failure}`);
  if (failures.length) process.exitCode = 1;
}

if (import.meta.main) {
  main().then(
    () => process.exit(process.exitCode ?? 0), // an app that was given up must not keep this alive
    (error: unknown) => {
      console.error(error);
      process.exit(1);
    },
  );
}
