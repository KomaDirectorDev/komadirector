// What the user does before the first settings read has answered wins over the remembered workspace: a chosen
// workspace stays, text typed in the workspace on screen stays, and both become the remembered view. The read is held,
// so the order is always the same: the page opens, the user acts, the settings arrive.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { PROJECT_VIEWS_KEY, type ResumeView, isProjectViews, viewFor } from "../../src/frame/resume-model.ts";
import {
  BROWSERS, type Env, type WorkspaceId, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages,
} from "./harness.ts";

type WithDriver = { __komaDirectorMockDriver: { clickMenu(command: string): void } };
/** Long enough for the page to do what it must not do. */
const QUIET_MS = 500;
const INTENT = "she turns around";

for (const name of browserNames) {
  describe(`an early choice and the remembered workspace (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let folder = "";
    let ids: string[] = [];
    let release = (): void => {};
    afterEach(saveOnFailure(() => page, `restore early (${name})`));
    afterEach(async () => {
      await unrouteAndWait(page, release);
      await page?.context().close();
    });

    before(async () => {
      env = await startEnv();
      browser = await BROWSERS[name]!.launch();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const setting = (key: string, value: unknown) =>
      call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key } }, body: value as never }));
    const remembered = async (of: string): Promise<ResumeView | null> => {
      const views: unknown = (await call(env.client.api.GET("/settings"))).values[PROJECT_VIEWS_KEY];
      return isProjectViews(views) ? viewFor(views, of) : null;
    };
    const untilRemembered = async (of: string, wanted: ResumeView) => {
      const deadline = Date.now() + 10_000;
      for (;;) {
        const now = await remembered(of);
        if (JSON.stringify(now) === JSON.stringify(wanted)) return;
        if (Date.now() > deadline) assert.fail(`remembered ${JSON.stringify(now)}, not ${JSON.stringify(wanted)}`);
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
    };
    const button = (workspace: WorkspaceId) => page.getByTestId(`workspace-${workspace}`);
    const shows = (workspace: WorkspaceId) => page.locator(`[data-testid=workspace-${workspace}][aria-pressed=true]`).waitFor({ timeout: 10_000 });
    const showsGap = (after: number) =>
      page.locator(`[data-testid=gap-row][data-active=true][data-gap-key="${ids[after]}->${ids[after + 1]}"]`).waitFor({ timeout: 10_000 });
    const intent = () => page.getByTestId("intent-card").locator("textarea").first();
    /** The settings have arrived and what the page does with them is over. */
    const settingsArrive = async () => {
      const answered = page.waitForResponse((r) => r.request().method() === "GET" && new URL(r.url()).pathname === "/settings" && r.ok());
      release();
      await (await answered).finished();
      await page.waitForTimeout(QUIET_MS);
    };

    /**
     * A new project with three cuts whose remembered view is `workspace` on its second gap, opened in a page whose
     * settings reads are held until `release`. `failing`: they fail until then instead, or only the first `failing` do.
     */
    async function open(workspace: WorkspaceId, { failing = 0 } = {}): Promise<{ classified: () => number }> {
      await call(env.client.api.POST("/project/close"));
      page = await openUi(browser, env); // on no project, so no view is written and no gap is classified yet
      await page.goto("about:blank");
      await projectWithCuts(env, 3);
      const view = await call(env.client.api.GET("/project"));
      folder = view.folder;
      ids = view.project.cuts.map((c) => c.id);
      await setting(PROJECT_VIEWS_KEY, { [folder]: { workspace, gap: [ids[1], ids[2]] } });
      let held = true;
      const released = new Promise<void>((resolve) => (release = () => {
        held = false;
        resolve();
      }));
      let reads = 0;
      await page.route(/\/settings$/, async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        reads += 1;
        if (held && reads <= failing) {
          return route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ error: { type: "InternalError", message: "read failed" } }) });
        }
        await released;
        await route.continue();
      });
      let classified = 0;
      page.on("request", (r) => {
        if (r.method() === "POST" && new URL(r.url()).pathname === "/jobs") classified += 1;
      });
      await page.goto(`${env.origin}/`);
      await page.getByTestId("fill-workspace").waitFor();
      await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor();
      const deadline = Date.now() + 10_000;
      while (reads < (failing > 0 ? 2 : 1)) // the first read, and its one retry if it fails
      {
        assert.ok(Date.now() < deadline, "the page did not read the settings");
        await page.waitForTimeout(20);
      }
      return { classified: () => classified };
    }

    test("an intent typed in the Fill shown first stays, without a click on a workspace", async () => {
      await open("timeline");
      await intent().fill(INTENT);
      await settingsArrive();
      await shows("fill");
      assert.equal(await intent().inputValue(), INTENT);
      await showsGap(0); // the gap it is typed for stays on screen too
      await untilRemembered(folder, { workspace: "fill", gap: [ids[1]!, ids[2]!] });
    });

    test("Fill clicked and an intent typed: both stay", async () => {
      await open("timeline");
      await button("fill").click();
      await intent().fill(INTENT);
      await settingsArrive();
      await shows("fill");
      assert.equal(await intent().inputValue(), INTENT);
    });

    test("a click on the workspace already shown is a choice", async () => {
      await open("timeline");
      await button("fill").click();
      await settingsArrive();
      await shows("fill");
      await untilRemembered(folder, { workspace: "fill", gap: [ids[1]!, ids[2]!] });
    });

    test("an early click on Timeline is kept; Fill then shows the remembered gap", async () => {
      await open("fill");
      await button("timeline").click();
      await settingsArrive();
      await shows("timeline");
      await untilRemembered(folder, { workspace: "timeline", gap: [ids[1]!, ids[2]!] });
      await button("fill").click();
      await showsGap(1);
    });

    test("a gap chosen early is kept", async () => {
      await open("timeline");
      await page.getByTestId("gap-select").nth(0).click();
      await settingsArrive();
      await shows("fill");
      await showsGap(0);
      await untilRemembered(folder, { workspace: "fill", gap: [ids[0]!, ids[1]!] });
    });

    test("an early choice in the menu or with the keyboard is kept", async () => {
      await open("fill");
      await page.evaluate(() => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu("workspace.timeline"));
      await shows("timeline");
      await button("arrange").focus();
      await page.keyboard.press("Enter");
      await settingsArrive();
      await shows("arrange");
      await untilRemembered(folder, { workspace: "arrange", gap: [ids[1]!, ids[2]!] });
    });

    test("without an early choice the remembered view comes back, and the Fill shown before it starts no job", async () => {
      const { classified } = await open("timeline");
      // The plugins are there, so Fill could classify its gap by now.
      await page.getByTestId("gap-classify").waitFor();
      await page.waitForTimeout(QUIET_MS);
      assert.equal(classified(), 0, "nothing is classified in a Fill that is about to go away");
      await settingsArrive();
      await shows("timeline");
      assert.equal(classified(), 0);
      assert.deepEqual(await remembered(folder), { workspace: "timeline", gap: [ids[1], ids[2]] });
      await button("fill").click();
      await showsGap(1);
      await settleShownGap(env, page);
      assert.equal(classified(), 1, "only the gap the user sees");
    });

    test("a remembered Fill classifies the remembered gap only", async () => {
      const { classified } = await open("fill");
      await settingsArrive();
      await showsGap(1);
      await settleShownGap(env, page);
      assert.equal(classified(), 1);
    });

    test("settings that could not be read at first do not take typed text away when they arrive", async () => {
      await open("timeline", { failing: Infinity });
      await intent().fill(INTENT);
      release();
      await setting("ui.arrange.thumbSize", "small"); // the page reads its settings again
      await untilRemembered(folder, { workspace: "fill", gap: [ids[1]!, ids[2]!] });
      await shows("fill");
      assert.equal(await intent().inputValue(), INTENT);
    });

    test("settings that cannot be read: Fill classifies its gap by itself, and stays when they arrive later", async () => {
      const { classified } = await open("timeline", { failing: Infinity });
      await settleShownGap(env, page); // the user does nothing
      assert.equal(classified(), 1);
      release();
      await setting("ui.arrange.thumbSize", "medium"); // the page reads its settings again
      await page.waitForTimeout(QUIET_MS);
      await shows("fill");
      await showsGap(0);
      const kept = { workspace: "timeline", gap: [ids[1], ids[2]] };
      assert.deepEqual(await remembered(folder), kept, "the user has chosen nothing, so nothing else is remembered");
      await button("arrange").click();
      await untilRemembered(folder, { workspace: "arrange", gap: [ids[1]!, ids[2]!] });
    });

    for (const [what, act] of [
      ["Fill clicked", () => button("fill").click()],
      ["an intent typed", () => intent().fill(INTENT)],
    ] as const) {
      test(`the first choice after settings that arrived late is remembered, also when nothing on screen changes: ${what}`, async () => {
        await open("timeline", { failing: Infinity });
        await settleShownGap(env, page);
        const read = page.waitForResponse((r) => r.request().method() === "GET" && new URL(r.url()).pathname === "/settings" && r.ok());
        release();
        await setting("ui.arrange.thumbSize", "large"); // the page reads its settings again
        await (await read).finished();
        await page.waitForTimeout(QUIET_MS);
        assert.deepEqual(await remembered(folder), { workspace: "timeline", gap: [ids[1], ids[2]] }, "nothing chosen yet");
        await act();
        await untilRemembered(folder, { workspace: "fill", gap: [ids[1]!, ids[2]!] });
        await shows("fill");
      });
    }

    // Playwright can swipe only through Chromium's own protocol.
    if (name === "chromium") {
      /** Touches the middle of the intent field, moves the finger up by `distance` and lifts it; the pointer events the page got. */
      const touchIntent = async (distance: number): Promise<string[]> => {
        const cdp = await page.context().newCDPSession(page);
        await cdp.send("Emulation.setTouchEmulationEnabled", { enabled: true });
        await intent().scrollIntoViewIfNeeded();
        const box = (await intent().boundingBox())!;
        await page.evaluate(() => {
          const seen: string[] = ((globalThis as unknown as { seenPointers: string[] }).seenPointers = []);
          for (const type of ["pointerdown", "pointercancel", "pointerup", "click"]) window.addEventListener(type, () => seen.push(type), true);
        });
        const [x, y] = [box.x + box.width / 2, box.y + box.height / 2];
        await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y }] });
        for (let moved = 10; moved <= distance; moved += 10) {
          await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y - moved }] });
        }
        await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
        await page.waitForTimeout(100);
        return page.evaluate(() => (globalThis as unknown as { seenPointers: string[] }).seenPointers);
      };

      test("a swipe that starts on the intent field and scrolls is no choice", async () => {
        await open("timeline");
        assert.deepEqual(await touchIntent(120), ["pointerdown", "pointercancel"], "the browser took the touch for scrolling");
        await settingsArrive();
        await shows("timeline");
        assert.deepEqual(await remembered(folder), { workspace: "timeline", gap: [ids[1], ids[2]] });
      });

      test("a tap on the intent field is a choice", async () => {
        await open("timeline");
        assert.deepEqual(await touchIntent(0), ["pointerdown", "pointerup", "click"]);
        await settingsArrive();
        await shows("fill");
        await untilRemembered(folder, { workspace: "fill", gap: [ids[1]!, ids[2]!] });
      });
    }

    test("a first read that fails and a retry that answers: the remembered view comes back without a job", async () => {
      const { classified } = await open("timeline", { failing: 1 });
      await settingsArrive();
      await shows("timeline");
      assert.equal(classified(), 0);
      assert.deepEqual(await remembered(folder), { workspace: "timeline", gap: [ids[1], ids[2]] });
    });

    test("Alt+A without a field in focus is a choice", async () => {
      await open("timeline");
      await page.keyboard.press("Alt+a");
      await page.getByTestId("gap-prompt").waitFor();
      await settingsArrive();
      await shows("fill");
      assert.equal(await page.getByTestId("gap-prompt").isVisible(), true);
      await untilRemembered(folder, { workspace: "fill", gap: [ids[1]!, ids[2]!] });
    });

    test("a modifier key, a press beside every control and a script's event are no choice", async () => {
      await open("timeline");
      await page.getByTestId("gap-select").first().evaluate((element) => (element as HTMLElement).focus());
      for (const key of ["Shift", "Control", "Alt", "Meta"]) await page.keyboard.press(key);
      await page.getByTestId("intent-card").locator("strong").first().click(); // a caption
      await intent().dispatchEvent("pointerdown");
      await intent().dispatchEvent("input");
      await page.getByTestId("fill-workspace").dispatchEvent("click");
      await settingsArrive();
      await shows("timeline");
      assert.deepEqual(await remembered(folder), { workspace: "timeline", gap: [ids[1], ids[2]] });
    });

    test("an early choice does not reach another project opened meanwhile", async () => {
      await call(env.client.api.POST("/project/close"));
      const other = path.join(env.work, `other-${Date.now()}`);
      await call(env.client.api.POST("/project/create", { body: { folder: other } }));
      await call(env.client.api.POST("/cuts/import", { body: { files: await writeImages(path.join(env.work, "other-images"), 2, "other") } }));
      await open("fill");
      const views = (await call(env.client.api.GET("/settings"))).values[PROJECT_VIEWS_KEY] as Record<string, unknown>;
      await setting(PROJECT_VIEWS_KEY, { ...views, [other]: { workspace: "arrange", gap: null } });
      await button("timeline").click();
      await shows("timeline");
      await call(env.client.api.POST("/project/open", { body: { folder: other } }));
      await page.getByTestId("project-name").filter({ hasText: path.basename(other) }).waitFor();
      await settingsArrive();
      await shows("arrange");
      assert.deepEqual(await remembered(other), { workspace: "arrange", gap: null });
    });

    test("an early choice does not reach the next opening of the same project", async () => {
      await open("arrange");
      await button("timeline").click();
      await shows("timeline");
      const reopened = page.waitForResponse((r) => new URL(r.url()).pathname === "/project" && r.ok());
      await call(env.client.api.POST("/project/open", { body: { folder } }));
      await (await reopened).finished();
      await page.waitForTimeout(QUIET_MS);
      await settingsArrive();
      await shows("arrange");
      assert.deepEqual(await remembered(folder), { workspace: "arrange", gap: [ids[1], ids[2]] });
    });

    for (const when of ["after", "before"] as const) {
      test(`Save as into a folder with a remembered view, ${when} the settings arrive: the screen and its gap stay`, async () => {
        await call(env.client.api.POST("/project/untitled"));
        await call(env.client.api.POST("/cuts/import", { body: { files: await writeImages(path.join(env.work, "untitled-images"), 3, "untitled") } }));
        const { folder: untitled, project } = await call(env.client.api.GET("/project"));
        ids = project.cuts.map((c) => c.id);
        const target = path.join(env.work, `saved-${Date.now()}`);
        await setting(PROJECT_VIEWS_KEY, { [target]: { workspace: "timeline", gap: [ids[1], ids[2]] } });
        page = await openUi(browser, env);
        await button("fill").click();
        await settleShownGap(env, page);
        await untilRemembered(untitled, { workspace: "fill", gap: null });
        if (when === "before") {
          const released = new Promise<void>((resolve) => (release = resolve));
          await page.route(/\/settings$/, async (route) => {
            if (route.request().method() === "GET") await released;
            await route.continue();
          });
          await page.reload();
          await page.getByTestId("fill-workspace").waitFor();
        }
        await intent().fill(INTENT);
        await call(env.client.api.POST("/project/save-as", { body: { folder: untitled, target } }));
        await page.getByTestId("project-name").filter({ hasText: path.basename(target) }).waitFor();
        if (when === "before") await settingsArrive();
        // No gap was chosen, so none is remembered for the copy: not the one of the project that was there before.
        await untilRemembered(target, { workspace: "fill", gap: null });
        await shows("fill");
        await showsGap(0);
        assert.equal(await intent().inputValue(), INTENT);
      });
    }

    /** An untitled project with three cuts on screen, left in `workspace` with its second gap chosen and remembered. */
    async function untitledOnSecondGap(workspace: WorkspaceId): Promise<{ untitled: string; view: ResumeView }> {
      await call(env.client.api.POST("/project/untitled"));
      await call(env.client.api.POST("/cuts/import", { body: { files: await writeImages(path.join(env.work, "untitled-images"), 3, "untitled") } }));
      const { folder: untitled, project } = await call(env.client.api.GET("/project"));
      ids = project.cuts.map((c) => c.id);
      page = await openUi(browser, env);
      await button("fill").click();
      await page.getByTestId("gap-select").nth(1).click();
      await showsGap(1);
      await settleShownGap(env, page);
      await button(workspace).click();
      const view: ResumeView = { workspace, gap: [ids[1]!, ids[2]!] };
      await untilRemembered(untitled, view);
      return { untitled, view };
    }
    const showsProject = (of: string, name = path.basename(of)) => page.getByTestId("project-name").filter({ hasText: name }).waitFor();

    test("a project never seen before does not take over the gap of the untitled project before it", async () => {
      await call(env.client.api.POST("/project/close"));
      await projectWithCuts(env, 3); // no page has it on screen
      const { folder: unseen } = await call(env.client.api.GET("/project"));
      const { untitled, view } = await untitledOnSecondGap("fill");
      await call(env.client.api.POST("/project/open", { body: { folder: unseen } }));
      await showsProject(unseen);
      assert.deepEqual((await call(env.client.api.GET("/project"))).project.cuts.map((c) => c.id), ids, "both have the same cut ids");
      await untilRemembered(unseen, { workspace: "fill", gap: null });
      await shows("fill");
      await showsGap(0);
      assert.deepEqual(await remembered(untitled), view);
    });

    test("a new empty project after an untitled one gets a remembered view of its own", async () => {
      await untitledOnSecondGap("timeline");
      const fresh = path.join(env.work, `fresh-${Date.now()}`);
      await call(env.client.api.POST("/project/create", { body: { folder: fresh } }));
      await showsProject(fresh);
      await shows("arrange");
      await untilRemembered(fresh, { workspace: "arrange", gap: null });
    });

    test("an untitled project opened again gets its own view", async () => {
      const { untitled, view } = await untitledOnSecondGap("timeline");
      const other = path.join(env.work, `between-${Date.now()}`);
      await call(env.client.api.POST("/project/create", { body: { folder: other } }));
      await showsProject(other);
      await shows("arrange");
      await call(env.client.api.POST("/project/open", { body: { folder: untitled } }));
      await showsProject(untitled, "Untitled");
      await shows("timeline");
      assert.deepEqual(await remembered(untitled), view);
      await button("fill").click();
      await showsGap(1);
    });

    test("Save as of an untitled project keeps its view and gap, before and after the window starts again", async () => {
      const { untitled, view } = await untitledOnSecondGap("fill");
      await page.reload();
      await showsGap(1);
      const target = path.join(env.work, `kept-${Date.now()}`);
      await call(env.client.api.POST("/project/save-as", { body: { folder: untitled, target } }));
      await showsProject(target);
      await untilRemembered(target, view);
      await shows("fill");
      await showsGap(1);
      await page.reload();
      await showsProject(target);
      await showsGap(1);
      await shows("fill");
      assert.deepEqual(await remembered(target), view);
    });
  });
}
