// A workflow write the user approves applies to the approved pack only, end to
// end: real Electron shell, compiled UI and real Python core, the scripted ACP test agent, and a fake
// remote workflow store (the core's own plugin server over a generic fake plugin) whose write and outcome
// lookup answer for another pack. The window stays off screen and never steals focus (KOMADIRECTOR_TEST=1,
// test/launch.ts).
import { type CoreClient, call, subscribe } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { type ChildProcess, spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { Locator, Page } from "playwright-core";
import { followingClient } from "../../test/current-opening.ts";
import { developmentCore } from "../src/core.ts";
import { isAlive, until } from "./app-driver.ts";
import { corePid, type Launched, launch } from "./launch.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
const python = developmentCore(coreDir).python;
const agentCommand = JSON.stringify([python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

const PACK = "generate.remote-a";
const OTHER = "generate.remote-b";
const TOKEN_ENV = "KOMADIRECTOR_TEST_REMOTE_WORKFLOW_TOKEN";

/**
 * A remote workflow store serving pack `PACK` over the core's plugin server protocol, whose writes commit
 * but answer for pack `OTHER` (as a store that mixes up its packs would). Its outcome lookup replays that
 * answer. Prints `PORT <n>` once it listens; logs each write to stderr.
 */
const FAKE_REMOTE = `
import copy
import hashlib
import json
import os
import sys

import uvicorn
from pydantic import BaseModel

from komadirector.plugins import Health, Result, Role
from komadirector.plugins.server import create_plugin_server
from komadirector.plugins.workflow import (
    WorkflowBaseChangedError,
    WorkflowDiffView,
    WorkflowNodeSafety,
    WorkflowNodeSearchResult,
    WorkflowPackRead,
    WorkflowSafetyReport,
    WorkflowValidationResult,
    WorkflowWriteResult,
)

PACK, ANSWER_AS = sys.argv[1], sys.argv[2]


def sha(obj):
    return hashlib.sha256((json.dumps(obj, sort_keys=True) + "\\n").encode("utf-8")).hexdigest()


class Settings(BaseModel):
    steps: int = 20


class MixedUpStore:
    id = PACK
    version = "1.0.0"
    role = Role.GENERATE
    capabilities = frozenset({"two_references"})
    settings_schema = Settings
    resource = "remote"
    network = True
    uses_seed = True

    def __init__(self):
        self.workflow = {"1": {"class_type": "BaseNode", "inputs": {"steps": 20}}}
        self.mapping = {"id": PACK, "role": "generate", "parameters": {"steps": {"default": 20}}}
        self.revisions = 0

    def health(self):
        return Health.ok()

    def run(self, job, settings, progress):
        return Result.failure("this fake only edits workflows")

    def read_workflow_pack(self, project_folder=None):
        return WorkflowPackRead(
            plugin_id=PACK, role="generate", origin="remote",
            workflow=copy.deepcopy(self.workflow), mapping=copy.deepcopy(self.mapping),
            workflow_hash=sha(self.workflow), mapping_hash=sha(self.mapping),
        )

    def list_workflow_nodes(self, **kwargs):
        return WorkflowNodeSearchResult(total=0, offset=0, limit=20)

    def validate_workflow_edit(self, *, workflow=None, mapping=None, ops=None, new_pack=False):
        wf = copy.deepcopy(self.workflow if workflow is None else workflow)
        mp = copy.deepcopy(self.mapping if mapping is None else mapping)
        for op in ops or []:
            if op.get("op") == "set_input":
                wf[op["node_id"]]["inputs"][op["input"]] = op["value"]
        return WorkflowValidationResult(
            ok=True, live_checked=True, uses_only_builtin_nodes=True,
            nodes=[WorkflowNodeSafety(class_type="BaseNode", tier="builtin", reason="built-in")],
            diff=WorkflowDiffView(summary="1 value changed", lines=["Node 1: steps changed"]),
            workflow=wf, mapping=mp, workflow_hash=sha(wf), mapping_hash=sha(mp),
            before_workflow_hash=sha(self.workflow), before_mapping_hash=sha(self.mapping),
        )

    def supports_conditional_workflow_write(self):
        return True

    def apply_workflow_edit(self, project_folder, workflow, mapping, *, diff=None, note="", expected=None,
                            operation_key=None):
        if expected is not None and not expected.matches(sha(self.workflow), sha(self.mapping)):
            raise WorkflowBaseChangedError("the pack changed since the edit was validated")
        before = (sha(self.workflow), sha(self.mapping))
        self.workflow, self.mapping = copy.deepcopy(workflow), copy.deepcopy(mapping)
        self.revisions += 1
        print(f"apply committed to {PACK}, answering for {ANSWER_AS}", file=sys.stderr, flush=True)
        return WorkflowWriteResult(
            plugin_id=ANSWER_AS, revision=f"r{self.revisions:04d}",
            before_workflow_hash=before[0], after_workflow_hash=sha(self.workflow),
            before_mapping_hash=before[1], after_mapping_hash=sha(self.mapping),
        )

    def create_workflow_pack(self, *args, **kwargs):
        raise WorkflowBaseChangedError("this fake does not create packs")

    def revert_workflow_pack(self, *args, **kwargs):
        raise WorkflowBaseChangedError("this fake does not revert packs")

    def check_workflow_safety(self):
        return WorkflowSafetyReport(ok=True, workflow_hash=sha(self.workflow), mapping_hash=sha(self.mapping))


class Announce(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        print(f"PORT {self.servers[0].sockets[0].getsockname()[1]}", flush=True)


app = create_plugin_server(MixedUpStore(), token_env="${TOKEN_ENV}")
Announce(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")).run()
`.trimStart();

interface TrustFile {
  entries: { pluginId: string; workflowHash: string; mappingHash: string }[];
}

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

async function readEndpoint(page: Page): Promise<{ baseUrl: string; token: string } | null> {
  return page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint?: { baseUrl: string; token: string } | null } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint ?? null;
  });
}

/** Starts the fake remote store and resolves to its URL once it listens. */
async function startRemote(script: string, token: string): Promise<{ child: ChildProcess; url: string; log: () => string }> {
  const child = spawn(python, [script, PACK, OTHER], {
    env: { ...process.env, [TOKEN_ENV]: token },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let out = "";
  let err = "";
  child.stdout?.on("data", (chunk: Buffer) => (out += chunk.toString()));
  child.stderr?.on("data", (chunk: Buffer) => (err += chunk.toString()));
  const port = await until(
    async () => {
      if (child.exitCode !== null) throw new Error(`the fake remote store exited (${child.exitCode}): ${err}`);
      return /PORT (\d+)/.exec(out)?.[1] ?? null;
    },
    (p) => p !== null,
    "the fake remote store to listen",
    30_000,
  );
  return { child, url: `http://127.0.0.1:${port}`, log: () => err };
}

describe("a workflow write is bound to the approved pack", () => {
  let shell: Launched;
  let client: CoreClient;
  let work: string;
  let config: string;
  let remote: Awaited<ReturnType<typeof startRemote>> | undefined;
  let endpoint: { baseUrl: string; token: string };
  let unsubscribe: (() => void) | undefined;

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-workflow-approval-")));
    config = path.join(work, "config");
    await mkdir(path.join(config, "plugins"), { recursive: true });
    const script = path.join(work, "fake_remote_store.py");
    await writeFile(script, FAKE_REMOTE, "utf-8");
    const token = "remote-workflow-test-token";
    remote = await startRemote(script, token);
    // The remote pack, as a user adds a remote plugin: a manifest in the config folder's plugins/.
    await writeFile(
      path.join(config, "plugins", `${PACK}.plugin.json`),
      JSON.stringify({ id: PACK, runner: "remote", url: remote.url, tokenEnv: TOKEN_ENV }),
      "utf-8",
    );
    shell = await launch({ KOMADIRECTOR_CONFIG_DIR: config, [TOKEN_ENV]: token });
    shell.page.on("dialog", () => undefined);
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 60_000 });
    await shell.page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    const ready = await readEndpoint(shell.page);
    assert.ok(ready, "core endpoint must be ready");
    endpoint = ready;
    client = followingClient(endpoint);
    await call(client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
  });

  after(async () => {
    unsubscribe?.();
    try {
      if (client) await call(client.api.POST("/assistant/stop")).catch(() => undefined);
      const pid = shell ? await corePid(shell.app).catch(() => null) : null;
      if (shell) {
        // The test talked to the assistant in an Untitled project, so closing asks about saving it.
        await shell.app.evaluate(({ dialog }) => {
          dialog.showMessageBox = (async (...args: unknown[]) => {
            const options = args.at(-1) as { buttons?: string[] };
            const discard = options.buttons?.indexOf("Don't save") ?? -1;
            return { response: discard >= 0 ? discard : 0, checkboxChecked: false };
          }) as typeof dialog.showMessageBox;
        }).catch(() => undefined);
        await shell.close();
      }
      if (pid !== null) await until(async () => !isAlive(pid), (dead) => dead, `core pid ${pid} to exit`, 10_000);
    } finally {
      remote?.child.kill();
      if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    }
  });

  test("an approved edit of A whose store answers for B trusts and announces nothing for B, and A stays fenced", async () => {
    const { page } = shell;
    const plugin = await until(
      async () => (await call(client.api.GET("/plugins"))).plugins.find((p) => p.id === PACK) ?? null,
      (p) => p !== null,
      "the remote pack to load",
      30_000,
    );
    assert.equal(plugin?.workflowWriteFenced, false);
    const staged = await call(client.api.POST("/plugins/{plugin_id}/workflow/validate", {
      params: { path: { plugin_id: PACK } },
      body: { ops: [{ op: "set_input", node_id: "1", input: "steps", value: 30 }] },
    }));
    assert.ok(staged.proposalId, "the edit is staged");

    // Every plugin change the core announces, as another client on the event stream sees it.
    const announced: string[][] = [];
    let connected = false;
    unsubscribe = subscribe(endpoint.baseUrl, endpoint.token, (event) => {
      if (event.type === "hello") connected = true;
      if (event.type === "plugins.changed") announced.push(event.pluginIds);
    });
    await until(async () => connected, (c) => c, "the event stream to connect");

    // The user approves editing A in the dock.
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    await page.getByTestId("assistant-new-thread").click();
    await page.getByTestId("assistant-agent").filter({ hasText: "Fake agent" }).waitFor({ timeout: 30_000 });
    await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 60_000 });
    const args = { plugin_id: PACK, proposal_id: staged.proposalId, workflow_hash: staged.workflowHash, mapping_hash: staged.mappingHash };
    await page.getByTestId("assistant-input").fill(`tool apply_workflow_edit ${JSON.stringify(args)}`);
    await page.getByTestId("assistant-input").press("Enter");
    await page.getByTestId("workflow-approval-target").filter({ hasText: `Edit workflow ${PACK}` }).waitFor({ timeout: 30_000 });
    await page.getByTestId("approval-allow").click();
    const reply = entries(page, "agent").filter({ hasText: /^result:/ });
    await reply.first().waitFor({ timeout: 60_000 });
    assert.match(remote?.log() ?? "", /apply committed to generate\.remote-a, answering for generate\.remote-b/, "the store wrote");

    // Before: the core took the answer as committed for B. It trusted B's hashes on this machine, told the
    // clients B changed and answered success, though the user approved A only.
    const text = (await reply.first().textContent()) ?? "";
    assert.doesNotMatch(text, /"pluginId": "generate\.remote-b"/, `the agent is not told B was written: ${text}`);
    assert.match(text, /answered for pack 'generate\.remote-b'/, `the agent is told the outcome is unknown: ${text}`);
    const trustPath = path.join(config, "trusted-workflows.json");
    const trusted = existsSync(trustPath) ? (JSON.parse(await readFile(trustPath, "utf-8")) as TrustFile).entries : [];
    assert.deepEqual(trusted.map((e) => e.pluginId), [], "nothing is trusted for either pack");
    assert.ok(!announced.some((ids) => ids.includes(OTHER)), `no change is announced for B: ${JSON.stringify(announced)}`);
    const after = (await call(client.api.GET("/plugins"))).plugins.find((p) => p.id === PACK);
    assert.equal(after?.workflowWriteFenced, true, "A waits until its store answers for it");

    // The next edit asks the store again; it still answers for B, so A stays fenced and nothing is trusted.
    const again = await client.api.POST("/plugins/{plugin_id}/workflow/validate", {
      params: { path: { plugin_id: PACK } },
      body: { ops: [{ op: "set_input", node_id: "1", input: "steps", value: 40 }] },
    });
    assert.equal(again.response.status, 409);
    assert.match(JSON.stringify(again.error), /WorkflowTargetFencedError/);
    assert.ok(!existsSync(trustPath) || (JSON.parse(await readFile(trustPath, "utf-8")) as TrustFile).entries.length === 0);
    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
  });
});
