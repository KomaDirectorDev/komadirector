// A preprocessing step of a received project: the key variables it names are used only after the user saved the
// step's settings. Opening the form, or changing anything else of the steps, allows nothing.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

const PLUGIN = `
from PIL import Image
from pydantic import BaseModel
from komadirector.plugins import EnvVarName, Health, Result, Role


class KeySettings(BaseModel):
    api_key_env: EnvVarName = "MY_SERVICE_KEY"
    more_key_envs: list[EnvVarName] = []
    steps: int = 20


class KeyPlugin:
    id = "preprocess.key-test"
    version = "1.0.0"
    role = Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = KeySettings

    def health(self) -> Health:
        return Health.ok()

    def run(self, job, settings, progress):
        out = job.output_dir / "out.png"
        Image.new("RGB", (8, 8)).save(out)
        return Result.success([out], data={"read": [settings.api_key_env, *settings.more_key_envs]})


PLUGINS = [KeyPlugin]
`;
const ID = "preprocess.key-test";

for (const name of browserNames) {
  describe(`key names of a step (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let pluginDir: string;
    afterEach(saveOnFailure(() => page, `key names of a step (${name})`));

    before(async () => {
      pluginDir = await mkdtemp(path.join(tmpdir(), "komadirector-step-key-"));
      const target = path.join(pluginDir, "step_key_plugin.py");
      await writeFile(target, PLUGIN, "utf-8");
      env = await startEnv({ manifests: { key: { id: ID, runner: "process", target } } });
      await projectWithCuts(env, 1);
      browser = await BROWSERS[name]!.launch();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
      if (pluginDir) await rm(pluginDir, { recursive: true, force: true, maxRetries: 5 });
    });

    const step = async () => (await call(env.client.api.GET("/project"))).project.cuts[0]!.preprocess[0]!;
    /** What each job read, oldest first. */
    const read = async () => (await call(env.client.api.GET("/jobs"))).jobs.map((job) => job.data.read);

    /** Press Run and give the core's answer. */
    const run = async (): Promise<number> => {
      const answer = page.waitForResponse((r) => r.url().includes("/preprocess/run") && r.request().method() === "POST");
      await page.getByTestId("preprocess-run").click();
      return (await answer).status();
    };
    /** Do something that changes the steps, and wait until the core has saved them. */
    const change = async (action: () => Promise<void>): Promise<void> => {
      const answer = page.waitForResponse((r) => r.url().endsWith("/preprocess") && r.request().method() === "PUT");
      await action();
      assert.equal((await answer).status(), 200);
    };

    test("are used only after Save settings, which lists them", async () => {
      const received = { api_key_env: "SOMEONE_ELSES_CHOICE", more_key_envs: ["ANOTHER_CHOICE"], steps: 20 };
      const cut = (await call(env.client.api.GET("/project"))).project.cuts[0]!;
      await call(env.client.api.PUT("/cuts/{cut_id}/preprocess", {
        params: { path: { cut_id: cut.id } },
        body: { steps: [{ pluginId: ID, settings: received, enabled: true }] }, // as it stood in the received file
      }));

      page = await openUi(browser, env);
      await page.getByTestId("workspace-arrange").click();
      await page.locator('[data-testid=cut-cell][data-index="0"]').click();
      await page.getByTestId("preprocess-step-settings").waitFor();

      const error = page.getByTestId("preprocess-error");
      assert.equal(await run(), 400);
      assert.match((await error.textContent()) ?? "", /step 1 \(preprocess\.key-test\).*'api_key_env', 'more_key_envs'.*Save settings/);

      const enabled = page.getByTestId("preprocess-step-enabled");
      await change(() => enabled.click()); // the box follows the core's answer
      await page.locator("[data-testid=preprocess-step].disabled").waitFor();
      await change(() => enabled.click());
      await page.locator("[data-testid=preprocess-step]:not(.disabled)").waitFor();
      await page.getByTestId("preprocess-step-settings").click();
      const names = page.getByTestId("preprocess-key-names").locator("li");
      await names.nth(1).waitFor();
      assert.deepEqual(await names.allTextContents(), [
        'api_key_env: "SOMEONE_ELSES_CHOICE"', 'more_key_envs: ["ANOTHER_CHOICE"]',
      ]);
      const steps = page.locator("#plugin-settings-preprocess_key-test_steps");
      await change(() => steps.fill("7"));
      assert.equal(await run(), 400); // the form was open and another setting changed: still not allowed
      assert.deepEqual(await read(), []);

      await change(() => page.getByTestId("preprocess-save-settings").click());
      await error.waitFor({ state: "detached" });
      assert.equal(await run(), 200);
      await page.getByTestId("preprocess-step-status").filter({ hasText: "done" }).waitFor({ timeout: 15_000 });
      assert.deepEqual(await read(), [["SOMEONE_ELSES_CHOICE", "ANOTHER_CHOICE"]]);

      const key = page.locator("#plugin-settings-preprocess_key-test_api_key_env");
      await change(() => key.fill("MY_OTHER_KEY"));
      await names.filter({ hasText: "MY_OTHER_KEY" }).waitFor();
      assert.equal(await run(), 400); // the user's own new name is saved in the same way
      await change(() => page.getByTestId("preprocess-save-settings").click());
      assert.equal(await run(), 200);
      await page.getByTestId("preprocess-step-status").filter({ hasText: "done" }).waitFor({ timeout: 15_000 });
      assert.deepEqual((await read()).at(-1), ["MY_OTHER_KEY", "ANOTHER_CHOICE"]);
      assert.deepEqual((await step()).settings, { api_key_env: "MY_OTHER_KEY", more_key_envs: ["ANOTHER_CHOICE"], steps: 7 });
    });
  });
}
