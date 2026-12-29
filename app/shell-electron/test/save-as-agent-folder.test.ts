// Continuing a past conversation after Save as and a restart keeps the agent's working folder:
// real Electron main, preload, compiled UI and Python core, with the scripted ACP test agent (no AI,
// no network).
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { openAssistantDock } from "../../test/assistant-dock.ts";
import { followingClient } from "../../test/current-opening.ts";
import { developmentCore } from "../src/core.ts";
import { stubSaveDialog, until } from "./app-driver.ts";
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

describe("Save as, restart, and Continue keeps the agent's working folder", () => {
  let shell: Launched | undefined;
  let work: string;

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-save-as-cwd-")));
  });

  after(async () => {
    if (shell) await shell.close({ allowForcedExit: true });
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  test("Untitled -> conversation -> Save as -> restart -> History Continue keeps cwd and session id", async () => {
    const configDir = path.join(work, "config");
    const target = path.join(work, "saved");

    // 1. Launch app, start a conversation in Untitled, record cwd and session id, then Save as.
    shell = await launch({ KOMADIRECTOR_CONFIG_DIR: configDir });
    const { app, page } = shell;
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });

    const client1 = followingClient(await endpointOf(shell));
    await call(client1.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));

    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    const input1 = page.getByTestId("assistant-input");
    const ready1 = page.getByTestId("assistant-state").and(page.locator("[data-state=ready]"));
    const replies1 = page.locator("[data-testid=assistant-entry][data-kind=agent]");

    await input1.and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
    await input1.fill("cwd");
    await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
    await input1.press("Enter");
    await replies1.nth(0).waitFor({ timeout: 60_000 });
    await ready1.waitFor({ timeout: 30_000 });
    await input1.and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
    const cwdBefore = (JSON.parse((await replies1.nth(0).innerText()).trim()) as { cwd: string }).cwd;

    await input1.fill("session");
    await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
    await input1.press("Enter");
    await replies1.nth(1).waitFor({ timeout: 30_000 });
    await ready1.waitFor({ timeout: 30_000 });
    await input1.and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
    const sessionBefore = (await replies1.nth(1).innerText()).trim();
    assert.match(sessionBefore, /^session: sess-/);

    await stubSaveDialog(app, target);
    await page.getByTestId("save-as").click();
    await page.getByTestId("project-name").filter({ hasText: /^saved$/ }).waitFor({ timeout: 15_000 });

    // Close the app (simulating a real restart).
    await shell.close({ allowForcedExit: true });
    shell = undefined;

    // 2. Relaunch the app with the same config dir; it reopens the saved project.
    shell = await launch({ KOMADIRECTOR_CONFIG_DIR: configDir });
    const page2 = shell.page;
    await page2.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page2.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    await page2.getByTestId("project-name").filter({ hasText: /^saved$/ }).waitFor({ timeout: 15_000 });

    // Open Assistant dock (if not already open from persisted UI state) -> History -> Continue.
    await openAssistantDock(page2);
    await page2.getByTestId("assistant-history").click();
    await page2.getByTestId("assistant-history-item").first().waitFor({ timeout: 15_000 });
    await page2.getByTestId("assistant-history-item").first().click();
    await page2.getByTestId("assistant-history-continue").waitFor({ timeout: 15_000 });
    await page2.getByTestId("assistant-history-continue").click();

    const ready2 = page2.getByTestId("assistant-state").and(page2.locator("[data-state=ready]"));
    await ready2.waitFor({ timeout: 60_000 });

    const input2 = page2.getByTestId("assistant-input");
    const replies2 = page2.locator("[data-testid=assistant-entry][data-kind=agent]");
    const countBefore = await replies2.count();

    await input2.and(page2.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
    await input2.fill("cwd");
    await page2.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
    await input2.press("Enter");
    await until(async () => replies2.count(), (n) => n > countBefore, "cwd reply after Continue", 30_000);
    await ready2.waitFor({ timeout: 30_000 });
    await input2.and(page2.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
    const cwdAfter = (JSON.parse((await replies2.nth(countBefore).innerText()).trim()) as { cwd: string }).cwd;

    await input2.fill("session");
    await page2.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
    await input2.press("Enter");
    await until(async () => replies2.count(), (n) => n > countBefore + 1, "session reply after Continue", 30_000);
    await ready2.waitFor({ timeout: 30_000 });
    await input2.and(page2.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
    const sessionAfter = (await replies2.nth(countBefore + 1).innerText()).trim();

    assert.equal(cwdAfter, cwdBefore, "resumed agent must run in the original working folder");
    assert.equal(sessionAfter, sessionBefore, "resumed agent must keep the same session id");
  });
});
