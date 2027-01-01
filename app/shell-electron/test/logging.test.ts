// The app log end to end (docs/logging.md): the real Electron shell (off screen, never focused)
// with a real core and a fake process plugin that prints credentials on stderr. Run twice:
//
// - diagnostic mode off (the default): shell-*.log and core-*.log hold lifecycle lines from every
//   part, and none of the raw outside text (the plugin's stderr, the renderer's console text);
// - diagnostic mode on: the raw lines are there too, each credential replaced by [REDACTED].
//
// Each credential has its own marker, so each assertion proves one path: an environment secret
// (registered at startup), a manifest `env` credential (registered before the plugin starts), a
// stored secret (registered when the shell hands it over), and the core's token (registered by the
// shell; sent on a line of its own where no shape rule could catch it).
//
// the manifest also marks a short credential under an ordinary name in `secretEnv` (redacted)
// and hands an ordinary value of 8+ characters (kept as it is). A second plugin prints its manifest
// credentials on stderr and dies at import: the error the API reports for it explains the death
// with that stderr, redacted.
import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import type { BridgeResult, CoreStatus, Json, SecretsStatus } from "@komadirector/shell-contract";
import type { Page } from "playwright-core";
import { type Launched, launch } from "./launch.ts";

const LEAKY_PLUGIN = `
import logging
import os
import sys

from pydantic import BaseModel

from komadirector.plugins import Health, Result, Role

class Settings(BaseModel):
    pass

# On stderr at import, in every health check and through logging, one marker per credential.
def leak(where):
    for marker, name in (("env", "GEMINI_API_KEY"), ("manifest", "LEAKY_SERVICE_TOKEN"), ("stored", "KOMADIRECTOR_COMFYUI_TOKEN"), ("short", "LEAKY_SHORT_AUTH"), ("ordinary", "LEAKY_PHASE")):
        print(f"leaky-{marker} {os.environ.get(name, '-')} ({where})", file=sys.stderr, flush=True)
    logging.getLogger("leaky").warning("leaky-logging %s", os.environ.get("GEMINI_API_KEY"))

leak("import")

class Plugin:
    id = "preprocess.fake-leaky"
    version = "1.0"
    role = Role.PREPROCESS
    capabilities = frozenset()
    settings_schema = Settings
    uses_seed = False

    def health(self):
        leak("health")
        # The protocol reply itself carries the short credential.
        return Health.ok("ready " + os.environ.get("LEAKY_SHORT_AUTH", "-"))

    def run(self, job, settings, progress):
        return Result.failure("not used")

PLUGINS = [Plugin]
`;

// Prints its manifest credentials on stderr and dies before the host can describe it.
const DYING_PLUGIN = `
import os
import sys

print("dying-tail", os.environ["DYING_SERVICE_TOKEN"], os.environ["DYING_SHORT_AUTH"], file=sys.stderr, flush=True)
sys.exit(3)
`;

type TestWindow = Window & { komaDirectorShell: { invoke(c: string, a: Json): Promise<BridgeResult> } };

async function invoke(page: Page, command: string, args: Json = null): Promise<BridgeResult> {
  return (await page.evaluate(
    ([c, a]: [string, unknown]) => (window as unknown as TestWindow).komaDirectorShell.invoke(c, a as Json),
    [command, args] as [string, unknown],
  )) as BridgeResult;
}

async function until<T>(read: () => Promise<T>, done: (value: T) => boolean, what: string, ms = 30_000): Promise<T> {
  const deadline = Date.now() + ms;
  for (;;) {
    const value = await read();
    if (done(value)) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}; last: ${JSON.stringify(value).slice(-3000)}`);
    await new Promise((r) => setTimeout(r, 100));
  }
}

/** The text of every file in `dir` whose name starts with `prefix`, joined. */
async function filesText(dir: string, prefix: string): Promise<string> {
  let names: string[];
  try {
    names = await readdir(dir);
  } catch {
    return "";
  }
  const texts = await Promise.all(names.filter((n) => n.startsWith(prefix)).sort().map((n) => readFile(path.join(dir, n), "utf8")));
  return texts.join("");
}

const random = (): string => Math.random().toString(36).slice(2, 12);
const envSecret = `env-gemini-${random()}-${random()}`;
const manifestSecret = `manifest-cred-${random()}-${random()}`;
const storedSecret = `stored-comfy-${random()}-${random()}`;
const bearer = `bearer-${random()}${random()}`;
// A short credential under an ordinary name, marked in `secretEnv`, and an ordinary 8+ character value.
const shortSecret = `Q${random().slice(0, 5)}`;
const ordinaryValue = `phase-${random()}`;

let work: string;
let shell: Launched | undefined;

before(async () => {
  work = await mkdtemp(path.join(tmpdir(), "komadirector-logging-"));
  const plugins = path.join(work, "config", "plugins");
  // In a subfolder without __init__.py: the folder loader does not import it in the core's process.
  await mkdir(path.join(plugins, "leaky"), { recursive: true });
  await writeFile(path.join(plugins, "leaky", "leaky.py"), LEAKY_PLUGIN);
  await writeFile(
    path.join(plugins, "leaky.plugin.json"),
    JSON.stringify({
      id: "preprocess.fake-leaky",
      runner: "process",
      target: "leaky/leaky.py:Plugin",
      env: { LEAKY_SERVICE_TOKEN: manifestSecret, LEAKY_SHORT_AUTH: shortSecret, LEAKY_PHASE: ordinaryValue },
      // The two managed credentials reach the plugin only because they are listed here.
      secretEnv: ["GEMINI_API_KEY", "KOMADIRECTOR_COMFYUI_TOKEN", "LEAKY_SHORT_AUTH"],
    }),
  );
  await mkdir(path.join(plugins, "dying"), { recursive: true });
  await writeFile(path.join(plugins, "dying", "dying.py"), DYING_PLUGIN);
  await writeFile(
    path.join(plugins, "dying.plugin.json"),
    JSON.stringify({
      id: "preprocess.fake-dying",
      runner: "process",
      target: "dying/dying.py:Plugin",
      env: { DYING_SERVICE_TOKEN: manifestSecret, DYING_SHORT_AUTH: shortSecret },
      secretEnv: ["DYING_SHORT_AUTH"],
    }),
  );
});

after(async () => {
  await shell?.close();
  await rm(work, { recursive: true, force: true, maxRetries: 5 });
});

interface Run {
  core: string;
  shell: string;
  files: string[];
  logs: string;
  canStore: boolean;
  token: string;
  /** What the API answered for the plugin that died at import (its health), as text. */
  dying: string;
  /** What the API answered for the leaky plugin's health, whose message carries its credential. */
  health: string;
}

/** Starts the app, makes every part log, closes it and returns what the log folder holds. */
async function run(name: string, diagnostic: boolean): Promise<Run> {
  const userData = path.join(work, name);
  const logs = path.join(userData, "logs");
  shell = await launch(
    {
      KOMADIRECTOR_CONFIG_DIR: path.join(work, "config"),
      GEMINI_API_KEY: envSecret,
      KOMADIRECTOR_LOG_LEVEL: "debug",
      KOMADIRECTOR_LOG_DIAGNOSTIC: diagnostic ? "1" : "0",
    },
    { userData },
  );
  const { page } = shell;
  const status = await until(
    async () => (await invoke(page, "core.status")) as { ok: true; value: CoreStatus },
    (r) => r.value.state !== "starting",
    "the core",
  );
  const endpoint = status.value.endpoint;
  assert.ok(endpoint, status.value.message ?? "no core");

  // A stored secret, when this machine can encrypt: the shell hands it to the core, which restarts
  // the plugin with it.
  const secrets = await invoke(page, "secrets.status");
  assert.ok(secrets.ok);
  const canStore = (secrets.value as SecretsStatus).available;
  if (canStore) assert.ok((await invoke(page, "secrets.set", { name: "KOMADIRECTOR_COMFYUI_TOKEN", value: storedSecret })).ok);

  // A health check: the plugin process leaks on stderr again (with the stored secret, if any).
  const health = await fetch(`${endpoint.baseUrl}/plugins/preprocess.fake-leaky/health`, {
    headers: { Authorization: `Bearer ${endpoint.token}` },
  });
  assert.equal(health.status, 200);
  const healthText = await health.text();
  // The plugin that died: the core explains it with the tail of its stderr.
  const dyingResponse = await fetch(`${endpoint.baseUrl}/plugins/preprocess.fake-dying/health`, {
    headers: { Authorization: `Bearer ${endpoint.token}` },
  });
  const dying = await dyingResponse.text();
  assert.equal(dyingResponse.status, 200, dying);

  // The renderer: its own records through log.write (the closed event and its typed fields always;
  // the free fields only in diagnostic mode, redacted), and an error on its console (raw text:
  // diagnostic mode only).
  const write = (message: string) =>
    invoke(page, "log.write", {
      level: "warning",
      event: "project.command-failed",
      error: "TypeError",
      module: "test/logging",
      message,
      project: "renderer-project-marker",
    });
  assert.ok((await write(`renderer-line Authorization: Bearer ${bearer}`)).ok);
  assert.ok((await write(`token-check ${endpoint.token}`)).ok);
  await page.evaluate((text) => console.error(text), `console-marker ${envSecret}`);
  // The shell reports the mode it writes with.
  assert.deepEqual(await invoke(page, "log.mode"), { ok: true, value: { diagnostic } });

  await until(
    () => filesText(logs, "core-"),
    (text) => /plugin process started: preprocess\.fake-leaky/.test(text) && (!diagnostic || text.includes("(health)")) &&
      (!diagnostic || !canStore || text.includes("leaky-stored [REDACTED] (health)")),
    "the plugin's lines in the core's log",
  );
  await until(
    () => filesText(logs, "shell-"),
    (text) => (diagnostic ? text.includes("token-check") : text.includes("project.command-failed")) && text.includes("renderer console"),
    "the renderer's lines in the shell's log",
  );
  await shell.close();
  shell = undefined;
  return {
    core: await filesText(logs, "core-"),
    shell: await filesText(logs, "shell-"),
    files: await readdir(logs),
    logs,
    canStore,
    token: endpoint.token,
    dying,
    health: healthText,
  };
}

async function assertNoSecret(result: Run): Promise<void> {
  for (const name of result.files) {
    const text = await readFile(path.join(result.logs, name), "utf8");
    for (const [what, secret] of [["env", envSecret], ["manifest", manifestSecret], ["stored", storedSecret], ["short", shortSecret], ["bearer", bearer], ["core token", result.token]]) {
      assert.ok(!text.includes(secret!), `${name} contains the ${what} secret`);
    }
  }
  // The plugin's own health message reaches the API with its credential redacted on receipt.
  assert.match(result.health, /ready \[REDACTED\]/);
  assert.ok(!result.health.includes(shortSecret), result.health);
  // The error that explains the dying plugin carries its stderr, every credential redacted.
  assert.match(result.dying, /exit code 3/);
  assert.match(result.dying, /dying-tail \[REDACTED\] \[REDACTED\]/);
  for (const secret of [manifestSecret, shortSecret]) assert.ok(!result.dying.includes(secret), result.dying);
}

test("diagnostic mode off: lifecycle lines from every part, no raw outside text, no secret", async () => {
  const result = await run("off", false);
  assert.ok(result.files.some((n) => /^core-\d{8}-\d{6}-\d+\.log$/.test(n)), result.files.join(", "));
  assert.ok(result.files.some((n) => /^shell-\d{8}-\d{6}-\d+\.log$/.test(n)), result.files.join(", "));
  // Every part's lifecycle is there.
  assert.match(result.core, / INFO {4}core komadirector: core [^\n]* starting/);
  assert.match(result.core, / plugin process started: preprocess\.fake-leaky/);
  assert.match(result.shell, / INFO {4}shell-main main: KomaDirector [^\n]* starting/);
  assert.match(result.shell, / shell-main main: core ready/);
  // A renderer record is its event and typed fields in the shell's words; no free field is written.
  assert.match(result.shell, / WARNING renderer project\.command-failed: a project command failed \(TypeError\)$/m);
  for (const free of ["renderer-line", "token-check", "test/logging", "renderer-project-marker"]) {
    assert.ok(!result.shell.includes(free), `the shell's log has the renderer's free field ${free}`);
  }
  assert.match(result.shell, / ERROR {3}renderer console: console error at [\w.-]+:\d+$/m);
  // No raw outside text.
  for (const marker of ["leaky-env", "leaky-manifest", "leaky-stored", "leaky-short", "leaky-ordinary", "leaky-logging"]) {
    assert.ok(!result.core.includes(marker), `the core's log has the plugin's raw ${marker} line`);
  }
  assert.ok(!result.shell.includes("console-marker"), "the shell's log has the console's raw text");
  await assertNoSecret(result);
});

test("diagnostic mode on: the raw lines are there too, every credential redacted", async (t) => {
  const result = await run("on", true);
  assert.match(result.core, / WARNING core komadirector\.logs: diagnostic mode on/);
  // Each credential reached the log through the plugin and was replaced, each by its own path.
  assert.match(result.core, / plugin:preprocess\.fake-leaky [^\n]*leaky-env \[REDACTED\] \(health\)/);
  assert.match(result.core, / plugin:preprocess\.fake-leaky [^\n]*leaky-manifest \[REDACTED\] \(health\)/);
  // a short credential marked in `secretEnv` is redacted; an ordinary 8+ character value is not.
  assert.match(result.core, / plugin:preprocess\.fake-leaky [^\n]*leaky-short \[REDACTED\] \(health\)/);
  assert.ok(result.core.includes(`leaky-ordinary ${ordinaryValue} (health)`), "an ordinary manifest value was redacted");
  assert.match(result.core, / WARNING plugin:preprocess\.fake-leaky [^\n]*leaky-logging \[REDACTED\]/);
  if (result.canStore) assert.match(result.core, /leaky-stored \[REDACTED\] \(health\)/);
  assert.match(result.shell, / ERROR {3}renderer console: [^\n]*console-marker \[REDACTED\]/);
  assert.match(
    result.shell,
    / WARNING renderer project\.command-failed \[project=renderer-project-marker\]: a project command failed \(TypeError\) in test\/logging: renderer-line Authorization: \[REDACTED\]/,
  );
  // The token is registered: on a line of its own, only registration could have replaced it.
  assert.match(result.shell, /token-check \[REDACTED\]/);
  await assertNoSecret(result);
  if (!result.canStore) t.skip("stored-secret handover not checked: safeStorage is unavailable on this machine");
});
