// Save as counts as saved from the moment the new folder is open: real Electron main, preload,
// compiled UI and Python core, with the scripted ACP test agent (no AI, no network).
//
// The failure is a real one, not a patched function: a plain file stands where the saved project's
// conversations belong, so the core cannot write there.
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { followingClient } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { developmentCore } from "../src/core.ts";
import { stubOpenDialog, stubSaveDialog, until } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

describe("Save as when the assistant's history cannot be moved", () => {
  let shell: Launched;
  let work: string;

  before(async () => {
    // realpath: the core names a history after the resolved folder, so no 8.3 short names here.
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-save-as-history-")));
    shell = await launch({ KOMADIRECTOR_CONFIG_DIR: path.join(work, "config") });
  });

  after(async () => {
    if (shell) await shell.close({ allowForcedExit: true });
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  /** The folder of a project's conversations in app data, named as `history.project_key` does. */
  const threadsOf = (project: string): string => {
    const name = process.platform === "win32" ? project.toLowerCase() : project;
    return path.join(work, "config", "threads", createHash("sha256").update(name, "utf-8").digest("hex").slice(0, 32));
  };

  test("the project is saved and announced, the user is told, and opening it again moves the conversation", async () => {
    const { app, page } = shell;
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as {
        komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> };
      };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint, "core endpoint must be ready");
    const client = followingClient(endpoint);
    await call(client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
    const untitled = (await call(client.api.GET("/project"))).folder;

    // One conversation, kept with the untitled project.
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    await page.getByTestId("assistant-input").fill("hello");
    await page.getByTestId("assistant-input").press("Enter");
    const ready = page.getByTestId("assistant-state").and(page.locator("[data-state=ready]"));
    await page.locator("[data-testid=assistant-entry][data-kind=agent]").first().waitFor({ timeout: 60_000 });
    await ready.waitFor({ timeout: 30_000 });
    const { threadId } = await call(client.api.GET("/assistant"));
    assert.ok(threadId);
    const kept = path.join(threadsOf(untitled), `${threadId}.json`);
    await until(async () => existsSync(kept), (there) => there, "the conversation to be kept with the untitled project");

    const target = path.join(work, "saved");
    await mkdir(path.dirname(threadsOf(target)), { recursive: true });
    await writeFile(threadsOf(target), "in the way", "utf-8");
    await stubSaveDialog(app, target);
    await page.getByTestId("save-as").click();

    // Saved: the app works in the new folder, and nothing after the save was skipped.
    await page.getByTestId("project-name").filter({ hasText: /^saved$/ }).waitFor({ timeout: 15_000 });
    await page.getByTestId("save-as-warning").filter({ hasText: /The project was saved\. .*conversations are still with the original project\. Opening the saved project again/ }).waitFor();
    assert.equal((await call(client.api.GET("/project"))).folder, target);
    assert.equal((await call(client.api.GET("/settings"))).recentProjects[0]?.folder, target, "first in Recent");
    assert.equal(existsSync(path.join(untitled, ".komadirector-saved.json")), true, "the original is marked as saved");
    assert.equal(existsSync(path.join(work, "config", "save-as.json")), false, "no Save as is left to recover");
    assert.equal(existsSync(kept), true, "the conversation stays where it was");
    await ready.waitFor(); // the session goes on

    // The next time the project is opened its conversation follows. Stop the agent first: it keeps the
    // live conversation as it ends, which must not reach the new folder by that way instead. Stop answers
    // before that; the state says "stopped" only after it.
    await call(client.api.POST("/assistant/stop"));
    await until(async () => (await call(client.api.GET("/assistant"))).state, (s) => s === "stopped", "the agent to stop", 30_000);
    await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
    await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
    await rm(threadsOf(target));
    await stubOpenDialog(app, [target]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).first().click());
    await page.getByTestId("project-name").filter({ hasText: /^saved$/ }).waitFor({ timeout: 15_000 });
    const { threads } = await call(client.api.GET("/assistant/threads"));
    assert.deepEqual(threads.map((t) => t.id), [threadId]);
    assert.equal(existsSync(kept), false, "moved, not copied");
  });
});
