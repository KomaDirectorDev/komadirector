// Continuing a conversation whose agent ended by itself, from History or with the next message,
// runs the same agent session: real
// Electron main, preload, compiled UI and Python core, with the scripted ACP test agent (no AI, no
// network).
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { followingClient } from "../../test/current-opening.ts";
import { developmentCore } from "../src/core.ts";
import { until } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

async function endpointOf(shell: Launched): Promise<CoreEndpoint> {
  const endpoint = await shell.page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });
  assert.ok(endpoint, "core endpoint must be ready");
  return endpoint;
}

describe("Continue after the agent ended by itself", () => {
  let shell: Launched | undefined;
  let work: string | undefined;

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-agent-ended-")));
  });

  after(async () => {
    if (shell) await shell.close({ allowForcedExit: true });
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  test("the agent exits in a turn -> History Continue, then just the next message, run the same session", async () => {
    assert.ok(work);
    shell = await launch({ KOMADIRECTOR_CONFIG_DIR: path.join(work, "config") });
    const { page } = shell;
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    const client = followingClient(await endpointOf(shell));
    await call(client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));

    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    const input = page.getByTestId("assistant-input");
    const state = page.getByTestId("assistant-state");
    const ready = state.and(page.locator("[data-state=ready]"));
    const replies = page.locator("[data-testid=assistant-entry][data-kind=agent]");

    const send = async (text: string): Promise<void> => {
      await input.and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
      await input.fill(text);
      await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
      await input.press("Enter");
    };
    const askSession = async (): Promise<string> => {
      const count = await replies.count();
      await send("session");
      await until(async () => replies.count(), (n) => n > count, "the agent's reply", 60_000);
      await ready.waitFor({ timeout: 30_000 });
      return (await replies.nth(count).innerText()).trim();
    };

    const session = await askSession();
    assert.match(session, /^session: sess-/);

    await send("exit");
    await state.and(page.locator("[data-state=error]")).waitFor({ timeout: 30_000 });

    await page.getByTestId("assistant-history").click();
    await page.getByTestId("assistant-history-item").first().click({ timeout: 15_000 });
    await page.locator("[data-testid=assistant-history-continue]:enabled").click({ timeout: 15_000 });
    await ready.waitFor({ timeout: 60_000 });

    assert.equal(await askSession(), session, "the continued agent must run the session it had");

    // The agent ends in a turn again, and the user just writes on.
    await send("exit");
    await state.and(page.locator("[data-state=error]")).waitFor({ timeout: 30_000 });
    const conversation = (await call(client.api.GET("/assistant"))).threadId;
    const entries = page.getByTestId("assistant-entry");
    const shown = await entries.allTextContents();
    assert.equal(await askSession(), session, "the next message must run the session it had");
    assert.equal((await call(client.api.GET("/assistant"))).threadId, conversation);
    assert.deepEqual((await entries.allTextContents()).slice(0, shown.length), shown, "the old text stays on screen");
  });
});
