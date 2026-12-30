// Untitled project and Save as (scenario steps 1 and 8): the core starts with an untitled project
// as in the desktop app; the top bar names it "Untitled" with Save as…, and closing it with content asks
// Save as / Don't save / Cancel. Tested in Chromium and WebKit with the mock shell's dialogs.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectSwitch, reloadSettledWorkspace, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type Driver = {
  stubSaveDialog(path: string | null): void;
  stubOpenDialog(paths: string[] | null): void;
  readonly title: string;
};
async function stubSave(page: Page, target: string): Promise<void> {
  await page.evaluate((t) => (globalThis as unknown as { __komaDirectorMockDriver: Driver }).__komaDirectorMockDriver.stubSaveDialog(t), target);
}
async function stubOpen(page: Page, paths: string[]): Promise<void> {
  await page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: Driver }).__komaDirectorMockDriver.stubOpenDialog(p), paths);
}

async function windowTitle(page: Page): Promise<string> {
  return page.evaluate(() => (globalThis as unknown as { __komaDirectorMockDriver: Driver }).__komaDirectorMockDriver.title);
}

/** Imports one cut and waits until the UI shows it, so Close knows the project has content. */
async function importOne(env: Env, page: Page, name: string): Promise<void> {
  const [file] = await writeImages(path.join(env.work, `in-${name}`), 1, name);
  await call(env.client.api.POST("/cuts/import", { body: { files: [file!] } }));
  await page.getByTestId("workspace-arrange").click();
  await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
}

for (const name of browserNames) {
  describe(`untitled project (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `untitled (${name})`));

    before(async () => {
      env = await startEnv({ untitled: true });
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("the app starts on an untitled project with Save as…, not in Recent", async () => {
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      await page.getByTestId("save-as").waitFor();
      const view = await call(env.client.api.GET("/project"));
      assert.equal(view.untitled, true);
      assert.equal(path.basename(path.dirname(view.folder)), "untitled");
      assert.equal(await windowTitle(page), "Untitled — KomaDirector");
      assert.deepEqual((await call(env.client.api.GET("/settings"))).recentProjects, []);
    });

    test("closing with content asks; Cancel keeps it, Save as… saves it and closes", async () => {
      await importOne(env, page, "a");
      const untitledFolder = (await call(env.client.api.GET("/project"))).folder;
      await page.getByRole("button", { name: "Close", exact: true }).click();
      const prompt = page.getByTestId("close-untitled");
      await prompt.waitFor();
      await prompt.getByRole("button", { name: "Cancel" }).click();
      await prompt.waitFor({ state: "detached" });
      assert.equal((await call(env.client.api.GET("/project"))).folder, untitledFolder);

      const target = path.join(env.work, "saved", "ep01");
      await stubSave(page, target);
      await page.getByRole("button", { name: "Close", exact: true }).click();
      await projectSwitch(page, "close", () => prompt.getByRole("button", { name: "Save as…" }).click());
      await page.getByTestId("no-project").waitFor();
      assert.equal(existsSync(path.join(target, "project.json")), true);
      assert.equal(existsSync(untitledFolder), true, "copy-only Save as keeps the original untitled folder intact");
      assert.equal(existsSync(path.join(untitledFolder, ".komadirector-saved.json")), true);
      await page.locator(".recent button", { hasText: "ep01" }).waitFor();
    });

    test("Don't save discards the untitled project", async () => {
      // An untitled project is one in the app data folder's `untitled/`: make another one there.
      const folder = path.join(env.work, "config", "untitled", "second");
      await call(env.client.api.POST("/project/create", { body: { folder } }));
      await importOne(env, page, "b");
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      await page.getByRole("button", { name: "Close", exact: true }).click();
      await projectSwitch(page, "close", () => page.getByTestId("close-untitled").getByRole("button", { name: "Don't save" }).click());
      await page.getByTestId("no-project").waitFor();
      assert.equal(existsSync(folder), false);
      assert.equal((await call(env.client.api.GET("/settings"))).recentProjects.some((r) => r.folder.includes("second")), false);
    });

    test("a page imported but not split yet is content: closing asks", async () => {
      const folder = path.join(env.work, "config", "untitled", "paged");
      await call(env.client.api.POST("/project/create", { body: { folder } }));
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
      // Imported, not segmented yet: the blank cut is untouched, the page is the only work.
      const [pageFile] = await writeImages(path.join(env.work, "in-page"), 1, "page");
      await call(env.client.api.POST("/pages/import", { body: { path: pageFile! } }));
      await page.getByTestId("open-page-view").filter({ hasText: "Pages (1)" }).waitFor();
      const view = await call(env.client.api.GET("/project"));
      assert.deepEqual(view.project.cuts.map((c) => c.id), ["c000"]);
      assert.equal(view.hasContent, true);
      await page.getByRole("button", { name: "Close", exact: true }).click();
      const prompt = page.getByTestId("close-untitled");
      await prompt.waitFor();
      await projectSwitch(page, "close", () => prompt.getByRole("button", { name: "Don't save" }).click());
      await page.getByTestId("no-project").waitFor();
      assert.equal(existsSync(folder), false);
    });

    test("Save as… in the top bar gives the project its folder", async () => {
      const folder = path.join(env.work, "config", "untitled", "third");
      await call(env.client.api.POST("/project/create", { body: { folder } }));
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      const target = path.join(env.work, "ep02");
      await stubSave(page, target);
      await page.getByTestId("save-as").click();
      await page.getByTestId("project-name").filter({ hasText: "ep02" }).waitFor();
      assert.equal(await page.getByTestId("save-as").isDisabled(), true);
      assert.equal(await windowTitle(page), "ep02 — KomaDirector");
      const view = await call(env.client.api.GET("/project"));
      assert.equal(view.untitled, false);
      assert.equal(existsSync(folder), true, "copy-only Save as keeps the original untitled folder intact");
      assert.equal(existsSync(path.join(folder, ".komadirector-saved.json")), true);
    });

    test("New… from a saved project creates an untitled project without a folder dialog, and Save as… adds it to Recent", async () => {
      const saved = await call(env.client.api.GET("/project"));
      assert.equal(saved.untitled, false);
      await page.getByTestId("workspace-timeline").click();
      // If New… still opened a folder dialog, it would create a saved project here instead of untitled.
      const sentinel = path.join(env.work, "should-not-be-created");
      await stubSave(page, sentinel);
      await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await page.getByTestId("save-as").waitFor();
      assert.equal(existsSync(sentinel), false, "New… must not ask for a folder");
      assert.equal(await page.getByTestId("workspace-arrange").getAttribute("aria-pressed"), "true");
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
      const fresh = await call(env.client.api.GET("/project"));
      assert.equal(fresh.untitled, true);
      assert.equal(fresh.hasContent, false);
      assert.notEqual(fresh.session, saved.session);
      assert.equal(path.basename(path.dirname(fresh.folder)), "untitled");
      assert.deepEqual(fresh.project.cuts.map((c) => c.id), ["c000"]);

      // Save as… after New… gives the project its folder and adds it to Recent.
      const target = path.join(env.work, "ep03");
      await stubSave(page, target);
      await page.getByTestId("save-as").click();
      await page.getByTestId("project-name").filter({ hasText: /^ep03$/ }).waitFor();
      assert.equal(await page.getByTestId("save-as").isDisabled(), true);
      assert.equal(existsSync(path.join(target, "project.json")), true);
      assert.equal(existsSync(fresh.folder), true, "copy-only Save as keeps the original untitled folder intact");
      assert.equal(existsSync(path.join(fresh.folder, ".komadirector-saved.json")), true);
      const settings = await call(env.client.api.GET("/settings"));
      assert.ok(settings.recentProjects.some((r) => r.folder === target));
    });

    test("New… with an untitled project that has content asks Save as / Don't save / Cancel", async () => {
      await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await importOne(env, page, "new-guard");
      const firstUntitled = (await call(env.client.api.GET("/project"))).folder;

      await page.getByRole("button", { name: "New…", exact: true }).click();
      const prompt = page.getByTestId("close-untitled");
      await prompt.waitFor();
      await prompt.getByRole("button", { name: "Cancel" }).click();
      await prompt.waitFor({ state: "detached" });
      assert.equal((await call(env.client.api.GET("/project"))).folder, firstUntitled);

      await page.getByRole("button", { name: "New…", exact: true }).click();
      await prompt.waitFor();
      await projectSwitch(page, "untitled", () => prompt.getByRole("button", { name: "Don't save" }).click());
      await prompt.waitFor({ state: "detached" });
      await page.locator('[data-testid=cut-cell][data-cut-id="c000"]').waitFor();
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
      const next = await call(env.client.api.GET("/project"));
      assert.equal(next.untitled, true);
      assert.equal(next.hasContent, false);
      assert.notEqual(next.folder, firstUntitled);
      assert.equal(existsSync(firstUntitled), false, "Don't save discards the replaced untitled project");
    });

    test("Open… shelving an untitled project with content shows a notice with Reopen Untitled (finding 8)", async () => {
      await importOne(env, page, "shelved");
      const shelvedFolder = (await call(env.client.api.GET("/project"))).folder;
      const savedTarget = path.join(env.work, "ep03");
      await stubOpen(page, [savedTarget]);
      await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^ep03$/ }).waitFor();
      const notice = page.getByTestId("shelved-untitled-notice");
      await notice.waitFor();
      assert.match((await notice.textContent()) ?? "", /An unsaved "Untitled" project is kept in the app\./);
      assert.equal(existsSync(path.join(shelvedFolder, "project.json")), true);

      // Reopen Untitled brings back the shelved project and clears the notice.
      await projectSwitch(page, "open", () => notice.getByTestId("reopen-shelved-untitled").click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await notice.waitFor({ state: "detached" });
      assert.equal((await call(env.client.api.GET("/project"))).folder, shelvedFolder);

      // Clean up by discarding the shelved untitled project so the next test starts from a saved project.
      await page.getByRole("button", { name: "Close", exact: true }).click();
      await projectSwitch(page, "close", () => page.getByTestId("close-untitled").getByRole("button", { name: "Don't save" }).click());
      await page.getByTestId("no-project").waitFor();
    });

    test("New… with a running job asks to cancel jobs first", async () => {
      const savedTarget = path.join(env.work, "ep03");
      await call(env.client.api.POST("/project/open", { body: { folder: savedTarget } }));
      await page.getByTestId("project-name").filter({ hasText: /^ep03$/ }).waitFor();
      const files = await writeImages(path.join(env.work, "in-job"), 2, "job");
      await call(env.client.api.POST("/cuts/import", { body: { files } }));
      const { project } = await call(env.client.api.GET("/project"));
      const [a, b] = project.cuts;
      const job = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 4 }, settings: { step_delay_sec: 5 }, useCache: false },
      }));
      // After the switch the job belongs to an opening that is no longer open: GET /jobs/{id} answers
      // 404 (docs/design/project-opening.md). It runs in private storage under the config folder,
      // which is removed when it ends; a job ending after its opening was retired writes no run
      // record (docs/design/project-opening-queue.md).
      const record = path.join(savedTarget, "runs", `${job.id}.json`);
      const state = async () => {
        const answer = await env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } });
        if (answer.response.status !== 404) return answer.data?.state;
        return existsSync(path.join(env.work, "config", "jobs", job.id)) ? "running" : "ended";
      };
      await page.getByTestId("jobs-indicator").click();
      await page.locator(`[data-testid=job][data-job-id="${job.id}"][data-state="running"]`).waitFor();
      await page.getByTestId("jobs-indicator").click();

      await page.getByRole("button", { name: "New…", exact: true }).click();
      const prompt = page.getByTestId("switch-with-jobs");
      await prompt.filter({ hasText: "1 job is still queued or running" }).waitFor();
      await prompt.getByRole("button", { name: "Go back" }).click();
      await prompt.waitFor({ state: "detached" });
      assert.equal((await call(env.client.api.GET("/project"))).folder, savedTarget);
      assert.equal(await state(), "running");

      await page.getByRole("button", { name: "New…", exact: true }).click();
      await prompt.getByRole("button", { name: "Cancel jobs and continue" }).click();
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      const deadline = Date.now() + 15_000;
      while ((await state()) !== "ended") {
        assert.ok(Date.now() < deadline, "the job was not cancelled");
        await new Promise((r) => setTimeout(r, 50));
      }
      assert.equal(existsSync(record), false, "a job ending after its opening was retired is discarded");
    });

    test("several kept Untitled projects are listed; Dismiss lasts until the app starts again", async () => {
      const folders: string[] = [];
      for (const kept of ["kept-1", "kept-2"]) {
        folders.push((await call(env.client.api.POST("/project/untitled", { body: {} }))).folder);
        await importOne(env, page, kept);
      }
      const saved = path.join(env.work, "ep03");
      await call(env.client.api.POST("/project/open", { body: { folder: saved } }));
      await page.getByTestId("project-name").filter({ hasText: /^ep03$/ }).waitFor();
      const notice = page.getByTestId("shelved-untitled-notice");
      const items = page.getByTestId("open-kept-untitled");
      await notice.filter({ hasText: '2 unsaved "Untitled" projects are kept in the app.' }).waitFor();
      assert.equal(await items.count(), 0, "the list opens only when asked for");
      await page.getByTestId("dismiss-shelved-untitled").click();
      await notice.waitFor({ state: "detached" });

      // Fill can show for a moment after the reload, before Arrange is restored, and it classifies a gap without
      // a class. Opening a kept project while that job runs asks about the job first, so classify the gap before.
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      await reloadSettledWorkspace(env, page, "arrange"); // what a new start is for the page
      await notice.waitFor();
      await page.getByTestId("show-kept-untitled").click();
      assert.equal(await items.count(), 2);
      const text = (await notice.textContent()) ?? "";
      assert.match(text, /Untitled · 1 cut · changed /);
      for (const folder of folders) assert.ok(!text.includes(path.basename(folder)), "the app data folder is not shown");

      // Last changed first: the second one. The other stays on offer, also with no project open. The notice
      // stays through the switch, before the new list answers, so the workspace does not move.
      let answer = () => {};
      const held = new Promise<void>((resolve) => (answer = resolve));
      await page.route("**/project/untitled/kept", async (route) => {
        await held;
        await route.continue();
      });
      try {
        await notice.evaluate((el) => el.setAttribute("data-same", "yes"));
        const asked = page.waitForRequest("**/project/untitled/kept");
        await projectSwitch(page, "open", () => items.first().click()); // over although the new list is still held
        await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
        await asked;
        assert.equal(await notice.getAttribute("data-same", { timeout: 2_000 }), "yes", "the notice was not taken away");
        assert.equal(await items.count(), 0, "a switch closes the list");
      } finally {
        // Waits until the held request is continued; `unroute` would handle it first, and the handler would fail.
        await unrouteAndWait(page, answer);
      }
      assert.equal((await call(env.client.api.GET("/project"))).folder, folders[1]);
      await notice.filter({ hasText: 'An unsaved "Untitled" project is kept in the app.' }).waitFor();
      for (const next of [folders[0], undefined]) {
        await page.getByRole("button", { name: "Close", exact: true }).click();
        await projectSwitch(page, "close", () => page.getByTestId("close-untitled").getByRole("button", { name: "Don't save" }).click());
        await page.getByTestId("no-project").waitFor();
        if (next === undefined) break;
        await projectSwitch(page, "open", () => page.getByTestId("no-project").getByTestId("open-kept-untitled").click());
        await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
        assert.equal((await call(env.client.api.GET("/project"))).folder, next);
      }
      await page.getByTestId("kept-untitled-list").waitFor({ state: "detached" });
    });
  });
}
