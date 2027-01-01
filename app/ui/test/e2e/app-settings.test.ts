// The app settings dialog on the mock shell: opening it (gear, menu command, Mod+,),
// Connections (a secret through `secrets.*`, never shown back, reaching a plugin job; environment
// variables that win and lock a field; the ComfyUI packs folder that needs a core restart), Agents
// (built-in agents and the confirmed custom command) and Default plugins (used by Fill and Arrange,
// falling back to Auto). No secret may appear in the DOM, the page log, the app config files or the project.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { mkdir, mkdtemp, readdir, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import {
  BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleGapClassification, startEnv,
} from "./harness.ts";
import { LATE_ANSWERS, clearedSecretShowsStored, typedSecretStays } from "./typed-secret.ts";

/** A test value, not a real key; it must never show up anywhere but in the plugin's environment. */
const KEY = "kd-test-key-6f1d2c9a";
const COMFY_URL = "http://127.0.0.1:9";
const COMFY_TOKEN = "env-token-for-tests";

/** Lists GEMINI_API_KEY in its manifest's `secretEnv`, so its process receives the key. */
const LISTED = "prompt.key-check";
/** The same plugin without that list: its process never receives the key. */
const UNLISTED = "prompt.key-check-unlisted";

/** A process plugin whose job succeeds only when GEMINI_API_KEY reaches its environment. */
const keyCheckPlugin = (id: string): string => `
import os
from pydantic import BaseModel
from komadirector.plugins import DATA_PROMPT, Health, Result, Role


class KeyCheckSettings(BaseModel):
    pass


class KeyCheckPlugin:
    id = "${id}"
    version = "1.0.0"
    role = Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema = KeyCheckSettings

    def health(self) -> Health:
        return Health.ok()

    def run(self, job, settings, progress):
        if not os.environ.get("GEMINI_API_KEY"):
            return Result.failure("GEMINI_API_KEY is not set")
        return Result.success(data={DATA_PROMPT: "the key reached the plugin"})


PLUGINS = [KeyCheckPlugin]
`;

async function until<T>(read: () => Promise<T>, ok: (value: T) => boolean, what: string, timeoutMs = 20_000): Promise<T> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await read();
    if (ok(value)) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}; last: ${JSON.stringify(value)}`);
    await new Promise((resolve) => setTimeout(resolve, 80));
  }
}

async function runKeyCheck(env: Env, pluginId: string): Promise<{ state: string; error: string | null }> {
  const cuts = (await call(env.client.api.GET("/project"))).project.cuts;
  const job = await call(env.client.api.POST("/jobs", {
    body: { pluginId, input: { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src }, useCache: false },
  }));
  const done = await until(
    () => call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } })),
    (j) => j.state === "succeeded" || j.state === "failed" || j.state === "cancelled",
    "the key-check job",
    60_000,
  );
  return { state: done.state, error: done.error };
}

const connections = (env: Env) => call(env.client.api.GET("/connections"));
const plugin = async (env: Env, id: string) => (await call(env.client.api.GET("/plugins"))).plugins.find((p) => p.id === id);

/** Every file under `dir` as text (the app config folder: settings, connections, plugin manifests). */
async function filesUnder(dir: string): Promise<Map<string, string>> {
  const out = new Map<string, string>();
  for (const entry of await readdir(dir, { withFileTypes: true, recursive: true })) {
    if (!entry.isFile()) continue;
    const file = path.join(entry.parentPath, entry.name);
    out.set(file, await readFile(file, "utf-8"));
  }
  return out;
}

async function openSettings(page: Page, section: "general" | "connections" | "agents" | "plugins"): Promise<void> {
  const dialog = page.getByTestId("settings-dialog");
  if (!(await dialog.isVisible())) {
    await page.getByTestId("settings-button").click();
    await dialog.waitFor({ state: "visible" });
  }
  await page.getByTestId(`settings-nav-${section}`).click();
  await page.getByTestId(`settings-section-${section}`).waitFor({ state: "visible" });
}

async function closeSettings(page: Page): Promise<void> {
  await page.getByTestId("settings-dialog").getByRole("button", { name: "Done" }).click();
  await page.getByTestId("settings-dialog").waitFor({ state: "hidden" });
}

for (const name of browserNames) {
  describe(`app settings dialog (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    const pageLog: string[] = [];
    afterEach(saveOnFailure(() => page, `app settings dialog (${name})`));

    let pluginDir: string;

    before(async () => {
      pluginDir = await mkdtemp(path.join(tmpdir(), "komadirector-key-check-"));
      const listedFile = path.join(pluginDir, "key_check_plugin.py");
      const unlistedFile = path.join(pluginDir, "key_check_unlisted_plugin.py");
      await writeFile(listedFile, keyCheckPlugin(LISTED), "utf-8");
      await writeFile(unlistedFile, keyCheckPlugin(UNLISTED), "utf-8");
      env = await startEnv({
        manifests: {
          "key-check": { id: LISTED, runner: "process", target: listedFile, secretEnv: ["GEMINI_API_KEY"] },
          "key-check-unlisted": { id: UNLISTED, runner: "process", target: unlistedFile },
        },
        coreEnv: {
          // Hide this machine's variables; the ComfyUI URL and token come from the environment and win.
          GEMINI_API_KEY: "",
          KOMADIRECTOR_ACP_AGENT_COMMAND: "",
          KOMADIRECTOR_COMFYUI_PACKS_DIR: "",
          KOMADIRECTOR_COMFYUI_URL: COMFY_URL,
          KOMADIRECTOR_COMFYUI_TOKEN: COMFY_TOKEN,
        },
      });
      await projectWithCuts(env, 3);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      page.on("console", (m) => pageLog.push(m.text()));
      page.on("pageerror", (e) => pageLog.push(e.message));
      await settleGapClassification(env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
      if (pluginDir) await rm(pluginDir, { recursive: true, force: true, maxRetries: 5 });
    });

    test("opens from the gear, the menu command and Mod+, and moves between sections from the keyboard", async () => {
      const dialog = page.getByTestId("settings-dialog");
      await page.getByTestId("settings-button").click();
      await dialog.waitFor({ state: "visible" });
      // It opens on Connections, also after another section was shown.
      assert.equal(await page.getByTestId("settings-nav-connections").getAttribute("aria-selected"), "true");
      await page.getByTestId("settings-nav-agents").click();
      await closeSettings(page);

      await page.evaluate(() => (globalThis as unknown as { __komaDirectorMockDriver: { clickMenu(c: string): void } }).__komaDirectorMockDriver.clickMenu("app.settings"));
      await dialog.waitFor({ state: "visible" });
      await page.getByTestId("settings-section-connections").waitFor({ state: "visible" });
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });

      await page.keyboard.press("Control+Comma");
      await dialog.waitFor({ state: "visible" });
      await page.getByTestId("settings-nav-connections").focus();
      await page.keyboard.press("ArrowDown");
      await page.getByTestId("settings-section-agents").waitFor({ state: "visible" });
      assert.equal(await page.getByTestId("settings-nav-agents").getAttribute("aria-selected"), "true");
      assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("data-testid")), "settings-nav-agents");
      await page.keyboard.press("Home");
      await page.getByTestId("settings-section-general").waitFor({ state: "visible" });
      await page.keyboard.press("End");
      await page.getByTestId("settings-section-plugins").waitFor({ state: "visible" });
      await closeSettings(page);
    });

    test("Connections: the Gemini key is stored through the shell, never shown back, and a job uses it", async () => {
      // Without the key the plugin's job fails: no environment variable is set.
      assert.equal((await runKeyCheck(env, LISTED)).state, "failed");
      assert.notEqual((await plugin(env, "prompt.gemini-steps"))?.unavailableReason ?? null, null);

      await openSettings(page, "connections");
      const field = page.getByTestId("secret-GEMINI_API_KEY");
      assert.equal(await field.getAttribute("data-state"), "none");
      assert.equal(await page.getByTestId("service-gemini-state").innerText(), "Not set");
      await page.getByTestId("service-gemini-check").click();
      const before = await page.getByTestId("service-gemini-result").innerText();
      assert.match(before, /^Not available — /);

      const input = page.getByTestId("secret-GEMINI_API_KEY-input");
      assert.equal(await input.getAttribute("type"), "password");
      await input.fill(KEY);
      await page.getByTestId("connections-save").click();
      await page.getByTestId("secret-GEMINI_API_KEY-masked").waitFor();
      assert.equal(await page.getByTestId("service-gemini-state").innerText(), "Set");

      // Never shown back: not in the markup, not in any field's value.
      assert.ok(!(await page.content()).includes(KEY), "the key is in the DOM");
      const values = await page.evaluate(() => [...document.querySelectorAll("input")].map((i) => i.value));
      assert.ok(!values.some((v) => v.includes(KEY)), "the key is in a field");

      const view = await connections(env);
      assert.deepEqual(view.secrets.GEMINI_API_KEY, { set: true, source: "stored" });
      assert.ok(!JSON.stringify(view).includes(KEY));
      await until(() => plugin(env, "prompt.gemini-steps"), (p) => p?.unavailableReason === null, "prompt.gemini-steps to be ready");

      await page.getByTestId("service-gemini-check").click();
      await page.getByTestId("service-gemini-result").filter({ hasText: /^OK — / }).waitFor();
      assert.match(await page.getByTestId("service-gemini-result").innerText(), /prompt\.gemini-steps/);

      // The next job runs with the key, and still no variable was set for the core.
      assert.equal((await runKeyCheck(env, LISTED)).state, "succeeded");
      // A plugin whose manifest does not list the key does not receive it.
      const unlisted = await runKeyCheck(env, UNLISTED);
      assert.equal(unlisted.state, "failed");
      assert.match(unlisted.error ?? "", /GEMINI_API_KEY is not set/);
      // The core adds this only for a process started while it had the key: a process still running
      // from before the key was saved would fail without it.
      assert.match(
        unlisted.error ?? "",
        /has a value for GEMINI_API_KEY, but does not pass it to this plugin\..*"secretEnv" in key-check-unlisted\.plugin\.json/,
      );

      // Nothing secret in the app's files, the project or the page log.
      const files = await filesUnder(path.join(env.work, "config"));
      const projectFolder = (await call(env.client.api.GET("/project"))).folder;
      files.set("project.json", await readFile(path.join(projectFolder, "project.json"), "utf-8"));
      for (const [file, text] of files) assert.ok(!text.includes(KEY), `the key is in ${file}`);
      assert.ok(!pageLog.some((line) => line.includes(KEY)), "the key is in the page log");

      // Replace shows an empty password field; Remove clears the stored key.
      await page.getByTestId("secret-GEMINI_API_KEY-replace").click();
      assert.equal(await page.getByTestId("secret-GEMINI_API_KEY-input").inputValue(), "");
      await page.getByTestId("secret-GEMINI_API_KEY").getByRole("button", { name: "Cancel" }).click();
      await page.getByTestId("secret-GEMINI_API_KEY-remove").click();
      await page.getByTestId("secret-GEMINI_API_KEY-input").waitFor();
      await until(() => connections(env), (v) => v.secrets.GEMINI_API_KEY?.source === "none", "the key to be removed");
      await until(() => plugin(env, "prompt.gemini-steps"), (p) => p?.unavailableReason !== null, "prompt.gemini-steps to be unavailable");
      await closeSettings(page);
    });

    test("Fill: an in-process generator without its key is offline, Generate stays off and the reason leads to Connections", async () => {
      // An in-process plugin only answers health(); the core now shows a failed
      // check as unavailableReason, so a first-run user is not offered a Generate that can only fail.
      const gemini = await plugin(env, "generate.gemini");
      assert.ok(gemini, "generate.gemini comes with the core");
      assert.match(gemini.unavailableReason ?? "", /GEMINI_API_KEY.*Settings > Connections/);

      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      await page.getByTestId("generate-plugin-select").selectOption("generate.gemini");
      const reason = page.getByTestId("plugin-unavailable");
      await reason.waitFor();
      assert.match(await reason.innerText(), /GEMINI_API_KEY/);
      assert.ok(await page.getByTestId("generate-btn").isDisabled(), "Generate is on without the key");
      assert.ok(await page.getByTestId("preview-btn").isDisabled(), "Preview is on without the key");

      await reason.getByTestId("open-connections").click();
      await page.getByTestId("settings-section-connections").waitFor({ state: "visible" });
      await page.getByTestId("secret-GEMINI_API_KEY-input").fill(KEY);
      await page.getByTestId("connections-save").click();
      await page.getByTestId("secret-GEMINI_API_KEY-masked").waitFor();
      await closeSettings(page);
      // connections.changed: the core checks again and the UI reads the plugins again.
      await until(() => page.getByTestId("generate-btn").isEnabled(), Boolean, "Generate to turn on with the key");
      await reason.waitFor({ state: "detached" });

      // Removing the key turns it off again.
      await openSettings(page, "connections");
      await page.getByTestId("secret-GEMINI_API_KEY-remove").click();
      await page.getByTestId("secret-GEMINI_API_KEY-input").waitFor();
      await closeSettings(page);
      await until(() => page.getByTestId("generate-btn").isDisabled(), Boolean, "Generate to turn off without the key");
      await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
    });

    for (const late of LATE_ANSWERS) {
      test(`Connections: a key typed before the shell answers stays through ${late}`, async () => {
        await typedSecretStays(page, () => openSettings(page, "connections"), late);
        await closeSettings(page);
      });
    }

    test("Connections: typed text cleared before the shell answers leaves the stored key on screen", async () => {
      await clearedSecretShowsStored(page, () => openSettings(page, "connections"));
      await closeSettings(page);
    });

    test("Connections: environment variables win and lock their fields; a new packs folder needs a core restart", async () => {
      await openSettings(page, "connections");
      assert.equal(await page.getByTestId("service-comfyui-state").innerText(), "Environment variable");
      const token = page.getByTestId("secret-KOMADIRECTOR_COMFYUI_TOKEN");
      assert.equal(await token.getAttribute("data-state"), "env");
      assert.ok(await token.locator("input").isDisabled());
      assert.match(await token.locator("input").inputValue(), /KOMADIRECTOR_COMFYUI_TOKEN/);
      assert.ok(!(await page.content()).includes(COMFY_TOKEN), "the token is in the DOM");
      const url = page.locator("#comfyui-url");
      assert.ok(await url.isDisabled());
      assert.equal(await url.inputValue(), COMFY_URL);

      // A folder that does not exist is refused by the core.
      const packs = page.locator("#comfyui-packs");
      await packs.fill(path.join(env.work, "no-such-folder"));
      await page.getByTestId("connections-save").click();
      await page.getByTestId("connections-error").waitFor();

      const folder = path.join(env.work, "packs");
      await mkdir(folder, { recursive: true });
      await packs.fill(folder);
      await page.getByTestId("connections-save").click();
      await page.getByTestId("comfyui-restart-note").waitFor();
      assert.equal((await connections(env)).comfyuiPacksDir.value, folder);
      await closeSettings(page);
    });

    test("Agents: the built-in agents show their command state; the custom command needs a confirmation", async () => {
      await openSettings(page, "agents");
      for (const id of ["prompt.acp-agy", "prompt.acp-claude-code", "prompt.acp-codex"]) {
        const state = await page.getByTestId(`agent-${id}-state`).innerText();
        assert.ok(["Command found", "Not available", "Not installed"].includes(state), `${id}: ${state}`);
      }
      assert.match(await page.getByTestId("agent-custom-warning").innerText(), /runs as a program on this computer/);

      const command = '["komadirector-missing-agent", "acp"]';
      const save = page.getByTestId("agent-custom-save");
      const confirm = page.getByTestId("agent-custom-confirm");
      await page.getByTestId("agent-custom-command").fill(command);
      assert.ok(await save.isDisabled(), "saved without the confirmation");
      await confirm.check();
      await save.click();
      await until(() => connections(env), (v) => v.acpAgentCommand.value === command, "the command to be saved");
      await until(
        () => plugin(env, "prompt.acp-custom"),
        (p) => p === undefined || (p.unavailableReason ?? "").includes("komadirector-missing-agent"),
        "prompt.acp-custom to read the command",
      );
      assert.equal(await confirm.isChecked(), false);

      // Clearing runs nothing, so it needs no confirmation.
      await page.getByTestId("agent-custom-command").fill("");
      assert.ok(await confirm.isDisabled());
      await save.click();
      await until(() => connections(env), (v) => v.acpAgentCommand.value === null, "the command to be cleared");
      await closeSettings(page);
    });

    test("Default plugins: an app setting the Fill and Arrange workspaces start with; unavailable ones fall back to Auto", async () => {
      await openSettings(page, "plugins");
      const prompt = page.getByTestId("default-plugin-prompt-select");
      assert.equal(await prompt.inputValue(), "");
      assert.match(await prompt.locator("option").first().innerText(), /^Auto/);

      // prompt.gemini-steps has no key now: the row says why it would not be used.
      await prompt.selectOption("prompt.gemini-steps");
      assert.equal(await page.getByTestId("default-plugin-prompt").getAttribute("data-state"), "unavailable");
      assert.match(await page.getByTestId("default-plugin-prompt-reason").innerText(), /GEMINI_API_KEY/);

      await prompt.selectOption("prompt.fake-template");
      const preprocess = page.getByTestId("default-plugin-preprocess-select");
      const options = await preprocess.locator("option").evaluateAll((els) => els.map((e) => (e as HTMLOptionElement).value));
      const preprocessDefault = options.at(-1)!;
      assert.ok(preprocessDefault, "no preprocess plugin to choose");
      await preprocess.selectOption(preprocessDefault);
      await page.getByTestId("default-plugins-save").click();
      await page.getByTestId("default-plugins-saved").waitFor();
      const settings = await call(env.client.api.GET("/settings"));
      assert.equal(settings.values["plugins.default.prompt"], "prompt.fake-template");
      assert.equal(settings.values["plugins.default.preprocess"], preprocessDefault);
      await closeSettings(page);

      await page.getByTestId("workspace-fill").click();
      await until(() => page.getByTestId("prompt-plugin-select").inputValue(), (v) => v === "prompt.fake-template", "Fill to start with the default");

      await page.getByTestId("workspace-arrange").click();
      await page.locator('[data-testid=cut-cell][data-index="0"]').click();
      await page.getByTestId("preprocess-panel").waitFor();
      assert.equal(await page.getByTestId("preprocess-plugin-select").inputValue(), preprocessDefault);

      // Back to Auto deletes the setting; nothing went into the project.
      await openSettings(page, "plugins");
      await page.getByTestId("default-plugin-prompt-select").selectOption("");
      await page.getByTestId("default-plugins-save").click();
      await until(() => call(env.client.api.GET("/settings")), (s) => !("plugins.default.prompt" in s.values), "the prompt default to be deleted");
      const projectFolder = (await call(env.client.api.GET("/project"))).folder;
      assert.ok(!(await readFile(path.join(projectFolder, "project.json"), "utf-8")).includes("plugins.default"));
      await closeSettings(page);
      await page.getByTestId("workspace-fill").click();
    });

    test("without encrypted storage the secret fields say so and stay disabled", async () => {
      const second = await openUi(browser, env, { secretsAvailable: false });
      try {
        await second.getByTestId("settings-button").click();
        await second.getByTestId("settings-nav-connections").click();
        await second.getByTestId("secrets-unavailable").waitFor();
        assert.ok(await second.getByTestId("secret-GEMINI_API_KEY-input").isDisabled());
      } finally {
        await second.context().close();
      }
    });
  });
}
