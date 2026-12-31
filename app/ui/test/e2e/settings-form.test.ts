// Auto-generated plugin settings forms: defaults, validation errors, capability gating, and env-var hints.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { normalizeSettingsSchema } from "../../src/plugins/settingsSchema.ts";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, startEnv } from "./harness.ts";

const SCHEMA_TEST_PLUGIN = `
from pydantic import BaseModel, Field
from komadirector.plugins import EnvVarName, Health, Result, Role


class SchemaTestSettings(BaseModel):
    api_key_env: EnvVarName = "TEST_API_KEY"
    mask_strength: float = Field(
        0.5,
        ge=0,
        le=1,
        description="Only shown when the mask capability is present",
        json_schema_extra={"x-komadirector": {"capability": "mask"}},
    )


class SchemaTestPlugin:
    id = "generate.schema-test"
    version = "1.0.0"
    role = Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = SchemaTestSettings

    def health(self) -> Health:
        return Health.ok()

    def run(self, job, settings, progress):
        return Result.success()


PLUGINS = [SchemaTestPlugin]
`;

const MADE_UP_VALUE = "made-up-value-0082";

const pluginRow = (page: Page, id: string): Locator => page.locator(`[data-testid=plugin][data-plugin-id="${id}"]`);
const inputPrefix = (pluginId: string): string => `plugin-settings-${pluginId.replace(/[^a-zA-Z0-9_-]/g, "_")}`;

for (const name of browserNames) {
  describe(`plugin settings form (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `plugin settings form (${name})`));
    let pluginDir: string;

    before(async () => {
      pluginDir = await mkdtemp(path.join(tmpdir(), "komadirector-schema-plugin-"));
      const pluginFile = path.join(pluginDir, "schema_test_plugin.py");
      await writeFile(pluginFile, SCHEMA_TEST_PLUGIN, "utf-8");

      env = await startEnv({
        manifests: {
          custom: {
            id: "generate.schema-test",
            runner: "process",
            target: pluginFile,
            env: { TEST_API_KEY: MADE_UP_VALUE },
            secretEnv: ["TEST_API_KEY", "GEMINI_API_KEY"],
          },
        },
      });
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("plugins-ready").waitFor();
      await page.getByTestId("plugins-indicator").click();
      await page.getByTestId("plugin-panel").waitFor();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
      if (pluginDir) {
        await rm(pluginDir, { recursive: true, force: true, maxRetries: 5 });
      }
    });

    test("a plugin's row names the credentials it receives, never their values", async () => {
      const row = pluginRow(page, "generate.schema-test");
      assert.equal(
        await row.getByTestId("plugin-credentials").innerText(),
        "Receives credentials: TEST_API_KEY, GEMINI_API_KEY",
      );
      assert.equal(await pluginRow(page, "generate.fake-blend").getByTestId("plugin-credentials").count(), 0);
      assert.ok(!(await page.content()).includes(MADE_UP_VALUE));
    });

    test("ready plugins render and validate their defaults, and offline plugins explain why", async () => {
      const view = await call(env.client.api.GET("/plugins"));
      assert.ok(view.plugins.length >= 8);

      for (const plugin of view.plugins) {
        const row = pluginRow(page, plugin.id);
        await row.waitFor();
        if (plugin.unavailableReason !== null) {
          assert.equal(await row.getAttribute("data-state"), "offline");
          assert.equal(await row.getByTestId("plugin-reason").innerText(), `Offline: ${plugin.unavailableReason}`);
          assert.equal(await row.getByTestId("plugin-settings-toggle").count(), 0);
          continue;
        }
        assert.equal(await row.getAttribute("data-state"), "ready");
        assert.equal(await row.getByTestId("settings-form").count(), 0);

        await row.getByTestId("plugin-settings-toggle").click();
        await row.getByTestId("settings-form").waitFor();

        const normalized = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities);
        const hidden = new Set(normalized.hiddenFields);
        const prefix = inputPrefix(plugin.id);

        for (const [key, expected] of Object.entries(plugin.defaultSettings ?? {})) {
          if (hidden.has(key)) continue;
          const input = row.locator(`#${prefix}_${key}`);
          if (typeof expected === "boolean") {
            assert.equal(await input.isChecked(), expected, `${plugin.id}.${key} checkbox default`);
          } else {
            const tagName = await input.evaluate((el) => el.tagName);
            const actual =
              tagName === "SELECT"
                ? await input.evaluate((el) => (el as HTMLSelectElement).selectedOptions[0]?.textContent ?? "")
                : await input.inputValue();
            assert.equal(actual, String(expected), `${plugin.id}.${key} input default`);
          }
        }

        await row.getByTestId("plugin-settings-validate").click();
        await row.getByTestId("settings-valid").filter({ hasText: "Valid" }).waitFor();

        await row.getByTestId("plugin-settings-toggle").click();
        await row.getByTestId("settings-form").waitFor({ state: "detached" });
      }
    });

    test("out-of-range value displays server validation error and resets cleanly", async () => {
      const blend = pluginRow(page, "generate.fake-blend");
      await blend.getByTestId("plugin-settings-toggle").click();
      await blend.getByTestId("settings-form").waitFor();

      const spread = blend.locator(`#${inputPrefix("generate.fake-blend")}_spread`);
      await spread.fill("5");
      await blend.getByTestId("plugin-settings-validate").click();

      const errors = blend.getByTestId("settings-errors");
      await errors.waitFor();
      assert.match(await errors.innerText(), /spread/i);
      assert.match(await errors.innerText(), /less than or equal to 1/i);

      await blend.getByTestId("settings-reset").click();
      assert.equal(await spread.inputValue(), "0.6");
      assert.equal(await blend.getByTestId("settings-errors").count(), 0);

      await blend.getByTestId("plugin-settings-validate").click();
      await blend.getByTestId("settings-valid").filter({ hasText: "Valid" }).waitFor();

      await blend.getByTestId("plugin-settings-toggle").click();
      await blend.getByTestId("settings-form").waitFor({ state: "detached" });
    });

    test("hides capability-gated fields, shows env-var hint, and surfaces Pydantic pattern error", async () => {
      const schemaRow = pluginRow(page, "generate.schema-test");
      await schemaRow.getByTestId("plugin-settings-toggle").click();
      await schemaRow.getByTestId("settings-form").waitFor();

      const prefix = inputPrefix("generate.schema-test");
      assert.equal(await schemaRow.locator(`#${prefix}_mask_strength`).count(), 0);
      assert.equal(await schemaRow.getByLabel(/mask/i).count(), 0);

      const hint = schemaRow.getByTestId("env-var-hint");
      await hint.waitFor();
      assert.match(await hint.innerText(), /environment variable names only/i);

      const apiKeyInput = schemaRow.locator(`#${prefix}_api_key_env`);
      assert.equal(await apiKeyInput.inputValue(), "TEST_API_KEY");
      await apiKeyInput.fill("bad-name!");
      await schemaRow.getByTestId("plugin-settings-validate").click();

      const errors = schemaRow.getByTestId("settings-errors");
      await errors.waitFor();
      assert.match(await errors.innerText(), /api_key_env/i);
      assert.match(await errors.innerText(), /pattern/i);
    });
  });
}
