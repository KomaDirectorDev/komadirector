// "Reuse settings" of a saved run: the project names no environment variable for the next job.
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
    id = "generate.key-test"
    version = "1.0.0"
    role = Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = KeySettings

    def health(self) -> Health:
        return Health.ok()

    def run(self, job, settings, progress):
        out = job.output_dir / "out.png"
        Image.new("RGB", (8, 8)).save(out)
        return Result.success([out], seed=job.seed)


PLUGINS = [KeyPlugin]
`;
const ID = "generate.key-test";

for (const name of browserNames) {
  describe(`reuse settings (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let pluginDir: string;
    afterEach(saveOnFailure(() => page, `reuse settings (${name})`));

    before(async () => {
      pluginDir = await mkdtemp(path.join(tmpdir(), "komadirector-key-plugin-"));
      const target = path.join(pluginDir, "key_plugin.py");
      await writeFile(target, PLUGIN, "utf-8");
      env = await startEnv({ manifests: { key: { id: ID, runner: "process", target } } });
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
      if (pluginDir) await rm(pluginDir, { recursive: true, force: true, maxRetries: 5 });
    });

    /** The settings the project saved with this gap's runs, oldest first, once there are `count`. */
    const savedRuns = async (count: number): Promise<Record<string, unknown>[]> => {
      for (let i = 0; i < 100; i++) {
        const runs = (await call(env.client.api.GET("/project"))).project.gaps[0]?.runs ?? [];
        if (runs.length === count) return runs.map((run) => run.settings);
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      throw new Error(`expected ${count} saved runs`);
    };

    test("keeps the user's variable name and takes the other settings", async () => {
      const [a, b] = (await call(env.client.api.GET("/project"))).project.cuts;
      const settings = { api_key_env: "SOMEONE_ELSES_CHOICE", more_key_envs: ["ANOTHER_CHOICE"], steps: 33 };
      await call(
        env.client.api.POST("/jobs", {
          body: { pluginId: ID, gap: [a!.id, b!.id], input: { cut_a: a!.src, cut_b: b!.src }, settings },
        }),
      );
      assert.deepEqual(await savedRuns(1), [settings]); // the saved run names other variables

      page = await openUi(browser, env);
      await page.getByTestId("fill-advanced-toggle").click();
      // A lost click (#166) is reported here; later steps also find some of their controls in the Intent view.
      await page.getByTestId("fill-advanced-settings").waitFor();
      await page.getByTestId("generate-plugin-select").selectOption(ID);
      const key = page.locator("#plugin-settings-generate_key-test_api_key_env");
      const steps = page.locator("#plugin-settings-generate_key-test_steps");
      await page.getByTestId("reuse-run-settings").first().click();
      await page.waitForFunction((el) => (el as HTMLInputElement).value === "33", await steps.elementHandle());
      assert.equal(await key.inputValue(), "MY_SERVICE_KEY");

      await key.fill("MY_OTHER_KEY");
      await page.getByTestId("reuse-run-settings").first().click();
      assert.equal(await key.inputValue(), "MY_OTHER_KEY");
      await page.getByTestId("generate-btn").click();
      assert.deepEqual((await savedRuns(2))[1], { api_key_env: "MY_OTHER_KEY", more_key_envs: [], steps: 33 });
    });
  });
}
