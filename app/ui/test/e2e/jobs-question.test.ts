// Ending the app and Settings > Connections > Restart core cancel every job under way, in Chromium and
// WebKit with the mock shell: they ask "Cancel jobs and continue" like a project switch, after what is not saved or
// applied. The mock closes nothing and has no core to restart, so the tests read what the page answers or asks for. The
// real end of the app and the real restart are tested in shell-electron/test/quit.test.ts.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv } from "./harness.ts";

type WithDriver = { __komaDirectorMockDriver: { clickMenu(command: string): void; closeWindow(): Promise<{ proceed: boolean }>; readonly ownCloses: readonly { proceed: boolean }[] } };
const coreDir = path.resolve(import.meta.dirname, "../../../../core");
/** Asking again counts only this long after the reason came up (`AGAIN_AFTER_MS` in ui/src/frame/leaving.ts). */
const AGAIN_AFTER_MS = 1_000;

for (const name of browserNames) {
  describe(`jobs under way when the app or the core ends (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `jobs-question (${name})`));
    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await settleShownGap(env, page);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });
    afterEach(async () => {
      // The next test starts with no job under way.
      for (const job of (await call(env.client.api.GET("/jobs"))).jobs) {
        if (["queued", "running"].includes(job.state)) await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: job.id } } }));
      }
      await page.locator("[data-testid=jobs-running], [data-testid=jobs-queued]").first().waitFor({ state: "detached" });
    });

    const question = () => page.getByTestId("switch-with-jobs");
    const answer = (label: string) => question().getByRole("button", { name: label }).click();
    const closeWindow = async () => (await page.evaluate(() => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.closeWindow())).proceed;
    /** What the page answered to the closes it asked for itself. */
    const ownCloses = () => page.evaluate(() => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.ownCloses.map((close) => close.proceed));
    /** Whether the page holds a close back, so that the shell asks it. */
    const held = () => page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", { cancelable: true })));

    /** Starts a job that outlasts the test, the `count`th under way, and waits until the page knows it. */
    async function startJob(count: number): Promise<string> {
      const [a, b] = (await call(env.client.api.GET("/project"))).project.cuts;
      const { id } = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 64 }, settings: { step_delay_sec: 10 }, useCache: false },
      }));
      await page.waitForFunction((n) => {
        const shown = [...document.querySelectorAll("[data-testid=jobs-running], [data-testid=jobs-queued]")];
        return shown.reduce((sum, pill) => sum + Number.parseInt(pill.textContent ?? "0", 10), 0) === n;
      }, count);
      return id;
    }
    const isUnfinished = async (id: string) =>
      ["queued", "running"].includes((await call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }))).state);

    test("closing asks once about a job; Go back keeps it, and continuing closes the window", async () => {
      assert.equal(await held(), false, "nothing is under way");
      const id = await startJob(1);
      assert.equal(await held(), true);
      const before = (await ownCloses()).length;

      assert.equal(await closeWindow(), false, "the window stays while the question is up");
      await question().filter({ hasText: "1 job is still queued or running" }).filter({ hasText: "Closing the app cancels it." }).waitFor();
      assert.equal(await closeWindow(), false);
      assert.equal(await question().count(), 1, "one question");
      await answer("Go back");
      await question().waitFor({ state: "detached" });
      assert.equal(await isUnfinished(id), true);
      assert.equal((await ownCloses()).length, before);

      assert.equal(await closeWindow(), false);
      await answer("Cancel jobs and continue");
      await page.waitForFunction((n) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.ownCloses.length > n, before);
      assert.deepEqual((await ownCloses()).slice(before), [true]);
      assert.equal(await question().count(), 0, "not asked about the same job again");
    });

    test("a job that starts while the question is up is asked about too", async () => {
      await startJob(1);
      const before = (await ownCloses()).length;
      await closeWindow();
      await question().waitFor();
      await startJob(2);
      await answer("Cancel jobs and continue");
      await question().filter({ hasText: "2 jobs are still queued or running" }).getByTestId("switch-jobs-changed").waitFor();
      assert.deepEqual((await ownCloses()).slice(before), [false]);
      await answer("Cancel jobs and continue");
      await page.waitForFunction((n) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.ownCloses.length > n, before + 1);
      assert.deepEqual((await ownCloses()).slice(before), [false, true]);
    });

    for (const [command, does] of [["project.new", "Creating a new project"], ["project.close", "Closing the project"]] as const) {
      test(`${command}: "The jobs have ended" does not let it cancel a job that started meanwhile`, async () => {
        const { folder, opening } = await call(env.client.api.GET("/project"));
        const first = await startJob(1);
        await page.evaluate((c) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c), command);
        await question().filter({ hasText: "1 job is still queued or running" }).waitFor();
        const second = await startJob(2);
        await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: first } } }));
        await question().filter({ hasText: "The jobs have ended" }).filter({ hasText: `${does} cancels nothing now.` }).waitFor();

        await answer("Continue");
        await question().filter({ hasText: "1 job is still queued or running" }).filter({ hasText: `${does} cancels it.` })
          .getByTestId("switch-jobs-changed").waitFor();
        await answer("Go back");
        await question().waitFor({ state: "detached" });
        assert.equal(await isUnfinished(second), true);
        const now = await call(env.client.api.GET("/project"));
        assert.deepEqual([now.folder, now.opening], [folder, opening], "the project is still open");
      });
    }

    test("Restart core saves what is typed, stops for what is not applied, then asks about the job", async () => {
      // Unsent text in the assistant's box is kept over a restart, so it never stops it.
      const agent = [developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")];
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: JSON.stringify(agent) } }));
      await page.getByTestId("assistant-indicator").click();
      const message = page.getByTestId("assistant-input");
      await message.waitFor({ timeout: 15_000 });
      await message.fill("unsent message");

      const packs = path.join(env.work, "packs");
      await mkdir(packs);
      const settings = page.getByTestId("settings-dialog");
      const restart = page.getByTestId("comfyui-restart");
      /** The mock has no core to restart: its refusal tells that the page asked for it. */
      const asked = () => page.getByTestId("comfyui-restart-note").filter({ hasText: "Could not restart the core" });
      await page.getByTestId("settings-button").click();
      await page.getByTestId("settings-nav-connections").click();
      await page.locator("#comfyui-packs").fill(packs);
      await page.getByTestId("connections-save").click();
      await restart.waitFor();
      await page.getByRole("button", { name: "Close settings" }).click();

      await page.getByTestId("intent-card").locator("textarea").first().fill("not applied");
      const id = await startJob(1);
      await page.getByTestId("settings-button").click();
      await restart.click(); // still offered after Settings was closed
      await page.getByTestId("save-notice").filter({ hasText: /^Not applied yet, so not saved: the intent/ }).waitFor();
      assert.doesNotMatch(await page.getByTestId("save-notice").innerText(), /assistant message/);
      await settings.waitFor({ state: "hidden" }); // the notice is not behind Settings
      assert.equal(await question().count(), 0, "one at a time");

      await page.waitForTimeout(AGAIN_AFTER_MS + 100);
      await page.getByTestId("settings-button").click();
      await restart.click();
      await question().filter({ hasText: "Restarting the core cancels it." }).waitFor();
      await answer("Go back");
      await question().waitFor({ state: "detached" });
      assert.equal(await settings.isVisible(), true);
      assert.equal(await asked().count(), 0, "nothing was restarted");
      assert.equal(await isUnfinished(id), true);
      await page.getByRole("button", { name: "Close settings" }).click();

      // With the intent gone, typed text is saved on the way and only the job is asked about: not the unsent message.
      await page.getByTestId("intent-card").locator("textarea").first().fill("");
      await page.getByTestId("fill-advanced-toggle").click();
      await page.getByTestId("gap-prompt").fill("typed before the restart");
      await page.getByTestId("settings-button").click();
      await restart.click();
      await answer("Cancel jobs and continue");
      await asked().waitFor();
      assert.equal((await call(env.client.api.GET("/project"))).project.gaps[0]?.prompt.text, "typed before the restart");
      assert.equal(await message.inputValue(), "unsent message");
    });
  });
}
