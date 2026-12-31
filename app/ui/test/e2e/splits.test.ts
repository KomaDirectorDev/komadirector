// Split editing for segmented pages (FR-3) in Chromium & WebKit via shell-mock + real core.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { PNG } from "pngjs";
import { BROWSERS, type Env, browserNames, fetchRoute, openUi, saveOnFailure, startEnv, unrouteAndWait } from "./harness.ts";

/** Draws a synthetic 600×900 manga page with 4 bordered panels separated by white gutters. */
async function writeSyntheticPage(filePath: string): Promise<void> {
  const width = 600;
  const height = 900;
  const png = new PNG({ width, height });
  // Fill white background
  for (let i = 0; i < width * height; i++) {
    png.data.set([255, 255, 255, 255], i * 4);
  }
  const boxes: [number, number, number, number, [number, number, number]][] = [
    [310, 30, 570, 280, [205, 190, 170]],
    [30, 30, 290, 280, [120, 140, 175]],
    [30, 300, 570, 560, [60, 60, 70]],
    [30, 580, 570, 870, [180, 205, 185]],
  ];
  for (const [l, t, r, b, rgb] of boxes) {
    for (let y = t; y < b; y++) {
      for (let x = l; x < r; x++) {
        const border = x < l + 3 || x >= r - 3 || y < t + 3 || y >= b - 3;
        const idx = (y * width + x) * 4;
        png.data.set(border ? [0, 0, 0, 255] : [rgb[0], rgb[1], rgb[2], 255], idx);
      }
    }
  }
  await writeFile(filePath, PNG.sync.write(png));
}

/**
 * Waits until the core answered an Apply: the button reads "Apply splits" again. "Applying…" has no "*"
 * either, so a missing "*" is not enough: nothing can be edited before the answer.
 */
async function applied(page: Page): Promise<void> {
  await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 10_000 });
}

for (const name of browserNames) {
  describe(`split editing (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let pageImagePath: string;
    afterEach(saveOnFailure(() => page, `splits (${name})`));
    const pageImageWidths = new Set<string>();

    before(async () => {
      env = await startEnv();
      await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, "proj") } }));
      pageImagePath = path.join(env.work, "manga_page_01.png");
      await writeSyntheticPage(pageImagePath);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      page.on("request", (r) => {
        const url = new URL(r.url());
        if (url.pathname.startsWith("/img/file/pages/")) pageImageWidths.add(url.searchParams.get("w") ?? "");
      });
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("splits a page, edits polygons (drag vertex, add vertex, split, merge, delete, reorder), and applies cuts", async () => {
      await page.getByTestId("workspace-arrange").click();
      // A new project starts with one blank cut; the split cuts replace it.
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();

      // Stub native file picker to return our synthetic manga page.
      await page.evaluate((filePath) => {
        const driver = (globalThis as unknown as {
          __komaDirectorMockDriver: { stubOpenDialog(paths: string[]): void };
        }).__komaDirectorMockDriver;
        driver.stubOpenDialog([filePath]);
      }, pageImagePath);

      await page.getByTestId("split-pages").click();
      await page.getByTestId("page-split-view").waitFor();

      // Wait for automatic segmentation to finish and populate 4 cut polygons.
      await page.waitForFunction(() => document.querySelectorAll("[data-testid=split-polygon]").length === 4, null, {
        timeout: 15_000,
      });
      await page.getByTestId("segmenting-status").waitFor({ state: "detached" });

      // Attach a prompt on gap c001->c002 so we can verify vertex edits preserve it and deletions confirm.
      const initialProj = await call(env.client.api.GET("/project"));
      const [firstCutId, secondCutId] = initialProj.project.cuts.map((c) => c.id);
      assert.ok(firstCutId && secondCutId);
      await call(
        env.client.api.PUT("/gaps/{after}/{before}/prompt", {
          params: { path: { after: firstCutId, before: secondCutId } },
          body: { text: "keep on vertex edit", by: null },
        }),
      );

      // Verify the page image was served via a tier width (never w=0 original).
      await page.getByTestId("page-image").evaluate((img: HTMLImageElement) => img.decode());
      assert.ok(pageImageWidths.size > 0);
      for (const w of pageImageWidths) assert.notEqual(w, "0", `requested original page image w=${w}`);

      // Drag vertex 0 of split 0 and confirm its SVG coordinate changes.
      const v0 = page.locator("[data-testid=split-vertex][data-split-index='0'][data-vertex-index='0']");
      await v0.waitFor();
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      const beforeCx = Number(await v0.getAttribute("cx"));
      const box = (await v0.boundingBox())!;
      assert.ok(box.width > 0 && box.height > 0, `vertex box empty: ${JSON.stringify(box)}`);
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.mouse.move(box.x + box.width / 2 + 25, box.y + box.height / 2 + 15, { steps: 6 });
      await page.mouse.up();
      await page.waitForFunction(
        (prev) => {
          const el = document.querySelector("[data-testid=split-vertex][data-split-index='0'][data-vertex-index='0']");
          return el != null && Number(el.getAttribute("cx")) > prev + 5;
        },
        beforeCx,
        { timeout: 5_000 },
      );
      const afterCx = Number(await v0.getAttribute("cx"));
      assert.ok(afterCx > beforeCx + 5, `expected vertex cx to increase: ${beforeCx} -> ${afterCx}`);

      // Click edge midpoint 0 to insert a 5th vertex on split 0, then apply: cut ID and gap prompt must survive!
      await page.locator("[data-testid=split-midpoint][data-split-index='0'][data-edge-index='0']").click();
      assert.equal(await page.locator("[data-testid=split-vertex][data-split-index='0']").count(), 5);
      // A late answer, as on a busy machine: the next edit must still wait for it.
      await page.route("**/pages/*/splits", async (route) => {
        const response = await fetchRoute(route);
        await new Promise((resolve) => setTimeout(resolve, 500));
        await route.fulfill({ response });
      }, { times: 1 });
      try {
        await page.getByTestId("apply-splits").click();
        await applied(page);
      } finally {
        await unrouteAndWait(page);
      }
      const afterVertexEdit = await call(env.client.api.GET("/project"));
      assert.equal(afterVertexEdit.project.cuts[0]!.id, firstCutId);
      assert.equal(afterVertexEdit.project.gaps[0]?.prompt.text, "keep on vertex edit");

      // Split vertically -> 5 polygons; merge next -> back to 4; delete split 0 (which has an attached gap) -> 3.
      await page.getByTestId("split-vertical").click();
      assert.equal(await page.locator("[data-testid=split-polygon]").count(), 5);

      await page.getByTestId("merge-next").click();
      assert.equal(await page.locator("[data-testid=split-polygon]").count(), 4);

      await page.getByTestId("delete-split").click();
      assert.equal(await page.locator("[data-testid=split-polygon]").count(), 3);

      // Dismissing the confirm dialog cancels removal; accepting applies it.
      page.once("dialog", (d) => void d.dismiss());
      await page.getByTestId("apply-splits").click();
      await page.waitForTimeout(200);
      assert.equal((await call(env.client.api.GET("/project"))).project.cuts.length, 4);

      page.once("dialog", (d) => void d.accept());
      await page.getByTestId("apply-splits").click();
      await applied(page);

      const proj = await call(env.client.api.GET("/project"));
      assert.equal(proj.project.cuts.length, 3);
      assert.equal(proj.project.pages.length, 1);
      assert.equal(proj.project.pages[0]!.splits.length, 3);

      // Return to Arrange grid, select cut 0, and re-open Page view via "Edit split…".
      await page.getByTestId("back-to-grid").click();
      await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor();
      await page.locator("[data-testid=cut-cell][data-index='0']").click();
      await page.getByTestId("edit-split").click();
      await page.getByTestId("page-split-view").waitFor();
      assert.equal(await page.locator("[data-testid=split-polygon]").count(), 3);
    });

    test("the splits cannot be edited while they are applied, by mouse or keyboard; refused or done, they can", async () => {
      const SPLITS = "**/pages/*/splits";
      // The lock ends by itself after 5 s. The test holds that timer and ends it itself, so a slow PC has all the
      // time it needs for the checks.
      type Held = { __held: (() => void)[]; __realTimeout: typeof setTimeout };
      await page.evaluate(() => {
        const w = window as unknown as Held;
        const real = window.setTimeout;
        w.__held = [];
        w.__realTimeout = real;
        window.setTimeout = ((run: () => void, ms?: number, ...args: unknown[]) => {
          if (ms !== 5_000) return real(run, ms, ...args);
          w.__held.push(run);
          return real(() => undefined, 0);
        }) as unknown as typeof setTimeout;
      });
      const heldTimers = () => page.evaluate(() => (window as unknown as Held).__held.length);
      const status = page.getByTestId("applying-status");
      const shapes = () => page.getByTestId("split-polygon").evaluateAll((all) => all.map((one) => one.getAttribute("points")));
      const apply = page.getByTestId("apply-splits");
      const vertex = page.locator("[data-testid=split-vertex][data-vertex-index='0']");
      const middle = async (what: Locator) => {
        const box = (await what.boundingBox())!;
        return [box.x + box.width / 2, box.y + box.height / 2] as const;
      };
      const drag = async (what: Locator) => {
        const [x, y] = await middle(what);
        await page.mouse.move(x, y);
        await page.mouse.down();
        await page.mouse.move(x + 20, y + 20, { steps: 3 });
        await page.mouse.up();
      };
      const activeReleasers: (() => void)[] = [];
      /** Presses Apply and holds the request; `end` lets the core have it, or refuses it. */
      const applyHeld = async (press: () => Promise<void>) => {
        let end!: (refuse: boolean) => void;
        const gate = new Promise<boolean>((resolve) => (end = resolve));
        activeReleasers.push(() => end(false));
        const asked = page.waitForRequest(SPLITS, { timeout: 10_000 });
        await page.route(SPLITS, async (route) => {
          if (await gate) {
            await route.fulfill({
              status: 500, contentType: "application/json", headers: { "Access-Control-Allow-Origin": env.origin },
              body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
            });
          } else await route.continue();
        }, { times: 1 });
        const timers = await heldTimers();
        await press();
        await asked;
        await status.filter({ hasText: "cannot be edited until this is done, for 5 seconds at most" }).waitFor({ timeout: 5_000 });
        assert.ok(await heldTimers() > timers, "the end of the lock is held");
        return end;
      };

      try {
        await page.getByTestId("add-split").click();
        await page.locator("[data-testid=split-list-item][data-split-index='1']").click();
        // Applied by keyboard with a vertex still held by the mouse: the drag ends there.
        const [x, y] = await middle(vertex);
        await page.mouse.move(x, y);
        await page.mouse.down();
        await page.mouse.move(x + 10, y + 10, { steps: 2 });
        const end = await applyHeld(() => apply.press("Enter"));
        const sent = await shapes();
        assert.equal(sent.length, 4);
        await page.mouse.move(x + 40, y + 40, { steps: 3 });
        await page.mouse.up();
        assert.deepEqual(await shapes(), sent, "the held vertex stays");

        for (const id of ["add-split", "split-horizontal", "split-vertical", "merge-next", "delete-split", "revert-splits", "apply-splits", "run-segment"]) {
          assert.equal(await page.getByTestId(id).isDisabled(), true, id);
        }
        for (const id of ["move-split-up", "move-split-down"]) {
          assert.equal(await page.locator(`[data-testid=${id}]:enabled`).count(), 0, id);
        }
        for (const label of ["Earlier", "Later"]) {
          assert.equal(await page.getByRole("button", { name: label, exact: true }).isDisabled(), true, label);
        }
        await status.filter({ hasText: "cannot be edited" }).waitFor({ timeout: 5_000 }); // still locked: that is why

        // Refused: what was edited before Apply is still there and can be edited on.
        end(true);
        await page.getByTestId("split-error").filter({ hasText: "No space left on device" }).waitFor({ timeout: 5_000 });
        await status.waitFor({ state: "detached", timeout: 5_000 });
        assert.deepEqual(await shapes(), sent);
        await page.getByTestId("add-split").click();
        assert.equal((await shapes()).length, 5);

        // The mouse and the keyboard, during a second Apply.
        const done = await applyHeld(() => apply.click());
        const second = await shapes();
        await drag(vertex);
        await drag(page.locator("[data-testid=split-polygon][data-selected=true]"));
        await vertex.click({ button: "right" });
        await page.locator("[data-testid=split-midpoint][data-edge-index='0']").click();
        await page.locator(".page-stage").press("Delete");
        await page.locator(".page-stage").press("Backspace");
        assert.deepEqual(await shapes(), second, "nothing changed the splits");
        await status.filter({ hasText: "cannot be edited" }).waitFor({ timeout: 5_000 }); // still locked: that is why

        // The 5 s are over without an answer: editing opens again, Apply does not.
        await page.evaluate(() => {
          const w = window as unknown as Held;
          window.setTimeout = w.__realTimeout;
          for (const run of w.__held.splice(0)) run();
        });
        await status.filter({ hasText: "You can edit the splits again" }).waitFor({ timeout: 5_000 });
        assert.equal(await page.getByTestId("add-split").isDisabled(), false);
        assert.equal(await apply.isDisabled(), true);
        done(false);
        await applied(page);
        await status.waitFor({ state: "detached", timeout: 5_000 });
        assert.equal((await call(env.client.api.GET("/project"))).project.pages[0]!.splits.length, 5);
        await page.locator(".page-stage").focus();
        await page.locator("[data-testid=split-list-item][data-split-index='4']").click();
        await page.locator(".page-stage").press("Delete");
        assert.equal((await shapes()).length, 4, "the keyboard edits again");
      } finally {
        await unrouteAndWait(page, activeReleasers);
      }
    });

    test("Apply splits asks before removing a cut with preprocessing steps; Cancel keeps everything, Accept removes it", async () => {
      // Revert any leftover draft from the previous test so all saved splits are on screen.
      const revert = page.getByTestId("revert-splits");
      if (!(await revert.isDisabled())) {
        await revert.click();
      }
      const before = await call(env.client.api.GET("/project"));
      const splits = before.project.pages[0]!.splits;
      const targetIndex = splits.length - 1;
      const targetCutId = splits[targetIndex]!.cutId;
      assert.ok(targetCutId, "expected a saved cutId on the last split");
      const beforeCount = before.project.cuts.length;
      assert.equal(await page.locator("[data-testid=split-polygon]").count(), splits.length);

      // Add a preprocessing step to that cut (which has no gap, key, or timeline item) and wait for the UI to read it.
      const refreshed = page.waitForResponse(
        async (res) => {
          if (!res.url().endsWith("/project") || res.request().method() !== "GET" || res.status() !== 200) return false;
          const data = (await res.json()) as { project: { cuts: { id: string; preprocess: unknown[] }[] } };
          return data.project.cuts.find((c) => c.id === targetCutId)?.preprocess.length === 1;
        },
        { timeout: 10_000 },
      );
      await call(
        env.client.api.PUT("/cuts/{cut_id}/preprocess", {
          params: { path: { cut_id: targetCutId } },
          body: { steps: [{ id: null, pluginId: "preprocess.fake-bubbles", settings: {}, enabled: true }] },
        }),
      );
      await refreshed;

      // Delete that cut's split and press Apply: Cancel must keep both the edited splits on screen and the cut/steps.
      await page.locator(`[data-testid=split-list-item][data-split-index='${targetIndex}']`).click();
      await page.getByTestId("delete-split").click();
      assert.equal(await page.locator("[data-testid=split-polygon]").count(), splits.length - 1);

      const cancelPrompt = page.waitForEvent("dialog", { timeout: 5_000 }).then(async (d) => {
        const message = d.message();
        await d.dismiss();
        return message;
      });
      await page.getByTestId("apply-splits").click();
      const cancelMessage = await cancelPrompt;
      assert.match(cancelMessage, /preprocessing steps/);
      assert.doesNotMatch(cancelMessage, /gaps, keys, or timeline items/);
      assert.doesNotMatch(cancelMessage, /order/);

      assert.equal(await page.locator("[data-testid=split-polygon]").count(), splits.length - 1);
      await page.getByTestId("apply-splits").filter({ hasText: "Apply splits*" }).waitFor({ timeout: 5_000 });
      const afterCancel = await call(env.client.api.GET("/project"));
      assert.equal(afterCancel.project.cuts.length, beforeCount);
      assert.equal(afterCancel.project.cuts.find((c) => c.id === targetCutId)?.preprocess.length, 1);

      // Apply again and accept: the cut and its preprocessing step are removed.
      const acceptPrompt = page.waitForEvent("dialog", { timeout: 5_000 }).then(async (d) => {
        const message = d.message();
        await d.accept();
        return message;
      });
      await page.getByTestId("apply-splits").click();
      assert.equal(await acceptPrompt, cancelMessage);
      await applied(page);

      const afterAccept = await call(env.client.api.GET("/project"));
      assert.equal(afterAccept.project.cuts.length, beforeCount - 1);
      assert.equal(afterAccept.project.cuts.find((c) => c.id === targetCutId), undefined);
    });
  });
}
