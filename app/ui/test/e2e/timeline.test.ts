import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { test } from "node:test";
import type { Page, Request } from "playwright-core";
import { PNG } from "pngjs";
import { PROJECT_VIEWS_KEY, isProjectViews, viewFor } from "../../src/frame/resume-model.ts";
import { BROWSERS, browserNames, openUi, projectWithCuts, startEnv, unrouteAndWait } from "./harness.ts";

for (const name of browserNames) {
  test(`a refused length stays only until the real one changes or is made automatic (${name})`, { timeout: 60_000 }, async () => {
    const env = await startEnv();
    let browser;
    try {
      await projectWithCuts(env, 2);
      const { folder, project: { cuts, settings: { fps } } } = await call(env.client.api.GET("/project"));
      const [after, before] = [cuts[0]!, cuts[1]!];
      const picks = ["gaps/one.png", "gaps/two.png"];
      await mkdir(path.join(folder, "gaps"), { recursive: true });
      for (const pick of picks) await copyFile(path.join(folder, after.src), path.join(folder, pick));
      const pair = { path: { after: after.id, before: before.id } };
      await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", { params: pair, body: { chosen: picks } }));
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      const item = async () => {
        const { timeline } = (await call(env.client.api.GET("/project"))).project;
        const index = timeline.findIndex((entry) => entry.ref === picks[0]);
        return { index, frames: timeline[index]!.durationFrames };
      };
      const automatic = (await item()).frames;
      /** A change made in another window. */
      const elsewhere = async (change: { durationFrames?: number; motion?: "pan-left" }) =>
        call(env.client.api.PUT("/timeline/items/{index}", { params: { path: { index: (await item()).index } }, body: { folder, ref: picks[0]!, ...change } }));

      browser = await BROWSERS[name]!.launch({ headless: true });
      const page = await openUi(browser, env);
      await page.getByTestId("workspace-timeline").click();
      await page.getByRole("button", { name: "Select one.png" }).click();
      const frames = page.getByLabel("Duration in frames");
      const showsLength = (field: string, value: number) =>
        page.waitForFunction(([label, want]) => document.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)?.value === want,
          [field, String(value)] as const, { timeout: 5_000 });
      const alert = page.locator(".timeline-workspace > p.error");
      const refuse = async (field = frames) => {
        const answer = page.waitForResponse((r) => r.request().method() === "PUT" && r.status() >= 400);
        await field.fill("9999");
        await field.press("Enter");
        await answer;
        await alert.waitFor();
        assert.equal(await field.inputValue(), "9999", "a refused length stays, to be corrected or tried again");
      };
      const savesClean = async () => {
        await page.keyboard.press("Control+s");
        await page.locator("[data-testid=save-notice][data-kind=saved]").waitFor({ timeout: 5_000 });
        await page.getByTestId("dismiss-save-notice").click();
      };
      const auto = page.getByRole("button", { name: "Reset duration to automatic" });

      // Auto and Reset all: the length changes back to the automatic one.
      for (const reset of [auto, page.getByRole("button", { name: "Reset all to automatic" })]) {
        await frames.fill(String(automatic - 1));
        await frames.press("Enter");
        await auto.waitFor();
        await refuse();
        await reset.click();
        await showsLength("Duration in frames", automatic);
        await savesClean();
        assert.equal((await item()).frames, automatic);
      }

      // Auto when the length already equals the automatic one.
      await elsewhere({ durationFrames: automatic });
      await auto.waitFor();
      await refuse();
      await auto.click();
      await showsLength("Duration in frames", automatic);
      await savesClean();

      // Leaving the field does not send a refused length again: the error line would go and come back, and move
      // Auto from under the pointer during a click. Enter does.
      await refuse();
      let sent = 0;
      const count = (request: Request) => {
        if (request.method() === "PUT") sent += 1;
      };
      page.on("request", count);
      await frames.blur();
      await page.waitForTimeout(300); // long enough for a wrong request to go out
      assert.equal(sent, 0);
      await refuse();
      assert.equal(sent, 1);
      page.off("request", count);

      // Another window: an unrelated change keeps the refused length, a new length replaces it, for good.
      await refuse();
      await elsewhere({ motion: "pan-left" });
      await page.getByRole("button", { name: "Reset motion to automatic" }).waitFor();
      assert.equal(await frames.inputValue(), "9999");
      await elsewhere({ durationFrames: automatic - 2 });
      await showsLength("Duration in frames", automatic - 2);
      await elsewhere({ durationFrames: automatic });
      await showsLength("Duration in frames", automatic);
      await savesClean();

      // What is being typed is not dropped by a change elsewhere.
      await frames.fill("1");
      await elsewhere({ durationFrames: automatic - 3 });
      await page.locator(`.timeline-clip[data-ref="${picks[0]}"]`).filter({ hasText: `${((automatic - 3) / fps).toFixed(2)} s` }).waitFor({ timeout: 5_000 });
      assert.equal(await frames.inputValue(), "1");
      await frames.fill("");
      await frames.blur();
      await showsLength("Duration in frames", automatic - 3);

      // The gap's length follows the same rule.
      const gapFrames = page.getByLabel("Gap length in frames");
      const gapLength = Number(await gapFrames.inputValue());
      await page.route("**/gaps/*/*/duration", (route) => route.fulfill({
        status: 400,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "TimelineError", message: "refused" } }),
      }));
      try {
        await refuse(gapFrames);
        await call(env.client.api.PUT("/gaps/{after}/{before}/duration", { params: pair, body: { folder, durationFrames: gapLength + 6 } }));
        await showsLength("Gap length in frames", gapLength + 6);
        await savesClean();
      } finally {
        await unrouteAndWait(page);
      }

      // The same length typed again while it is being saved is that length, not a newer edit: a later change
      // elsewhere is not overwritten by leaving the field.
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/timeline/items/*", async (route) => {
        await gate;
        await route.continue();
      });
      try {
        const mine = automatic - 4;
        const asked = page.waitForRequest("**/timeline/items/*");
        await frames.fill(String(mine));
        await frames.press("Enter");
        await asked;
        await frames.fill("");
        await frames.fill(String(mine));
        const answered = page.waitForResponse("**/timeline/items/*");
        release();
        await answered;
        await auto.waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
      await elsewhere({ durationFrames: automatic - 5 });
      await showsLength("Duration in frames", automatic - 5);
      await frames.blur();
      await savesClean();
      assert.equal((await item()).frames, automatic - 5);
    } finally {
      await browser?.close();
      await env.close();
    }
  });

  test(`deleting a middle cut keeps the track and preview in sync (${name})`, { timeout: 60_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { folder } = await call(env.client.api.GET("/project"));
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      const { project: { timeline: [first, , last], settings: { fps } } } = await call(env.client.api.GET("/project"));
      assert.ok(first && last);
      const duration = first.durationFrames + last.durationFrames;

      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        await page.getByRole("button", { name: "Arrange", exact: true }).click();
        await page.locator('[data-testid=cut-cell][data-index="1"]').click();
        page.once("dialog", (dialog) => void dialog.accept());
        await page.keyboard.press("Delete");
        await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();

        await page.getByRole("button", { name: "Timeline", exact: true }).click();
        await page.getByText(`${(duration / fps).toFixed(2)} s · ${fps} fps`, { exact: true }).waitFor();
        assert.equal(await page.getByTestId("timeline-out-of-date").count(), 0);
        const canvas = page.getByLabel("Timeline preview");
        await canvas.locator(`xpath=self::*[@data-ref='${first.ref}']`).waitFor();
        await page.getByRole("button", { name: "Next item" }).click();
        await canvas.locator(`xpath=self::*[@data-ref='${last.ref}' and @data-drawn='${first.durationFrames}']`).waitFor();
        const scrubber = page.getByLabel("Preview position");
        assert.equal(await scrubber.inputValue(), String(first.durationFrames));
        assert.equal(await scrubber.getAttribute("max"), String(duration - 1));
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`moving still-image focus changes the zoomed preview (${name})`, { timeout: 60_000 }, async () => {
    const env = await startEnv();
    try {
      const red = [220, 30, 30];
      const blue = [30, 30, 220];
      const png = new PNG({ width: 90, height: 160 });
      for (let p = 0; p < png.width * png.height; p++) {
        png.data.set([...(p % png.width < png.width / 2 ? red : blue), 255], p * 4);
      }
      const image = path.join(env.work, "focus-card.png");
      await writeFile(image, PNG.sync.write(png));
      const folder = path.join(env.work, "focus-project");
      await call(env.client.api.POST("/project/create", { body: { folder } }));
      const { cuts: [cut] } = await call(env.client.api.POST("/cuts/import", { body: { files: [image] } }));
      assert.ok(cut);
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      await call(env.client.api.PUT("/timeline/items/{index}", {
        params: { path: { index: 0 } },
        body: { folder, ref: cut.id, durationFrames: 3, motion: "zoom_in" },
      }));

      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        await page.getByRole("button", { name: "Timeline", exact: true }).click();
        await page.getByRole("button", { name: `Select ${cut.name ?? cut.id}` }).click();
        const focus = page.getByRole("button", { name: /^Set focus/ });
        await page.waitForFunction(() => {
          const image = document.querySelector<HTMLImageElement>(".timeline-focus img");
          return Boolean(image?.complete && image.naturalWidth > 0);
        });
        await page.getByLabel("Preview position").fill("2");
        const canvas = page.getByLabel("Timeline preview");
        await canvas.locator("xpath=self::*[@data-drawn='2']").waitFor();

        for (const [at, expected] of [[0.1, red], [0.9, blue]] as const) {
          const box = (await focus.boundingBox())!;
          await focus.click({ position: { x: box.width * at, y: box.height * (at < 0.5 ? 0.2 : 0.8) } });
          await page.waitForFunction((rgb) => {
            const canvas = document.querySelector<HTMLCanvasElement>('canvas[aria-label="Timeline preview"]')!;
            const point = canvas.getContext("2d")!.getImageData(Math.floor(canvas.width / 2), Math.floor(canvas.height / 2), 1, 1);
            return rgb.every((value, i) => Math.abs(value - point.data[i]!) <= 4);
          }, expected);
        }
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`builds the timeline on open, says when it is out of date, and reopens it (${name})`, { timeout: 60_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { folder, project: { cuts } } = await call(env.client.api.GET("/project"));
      const [after, before, last] = cuts;
      assert.ok(after && before && last);
      const chosen = ["gaps/second.png", "gaps/first.png"];
      for (const candidate of chosen) {
        await copyFile(path.join(folder, after.src), path.join(folder, candidate));
      }
      await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", {
        params: { path: { after: after.id, before: before.id } },
        body: { chosen },
      }));

      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        // The first time Timeline opens on a project with cuts and no timeline, it builds it.
        const built = page.waitForResponse((response) => response.url().endsWith("/timeline/build"));
        await page.getByRole("button", { name: "Timeline", exact: true }).click();
        assert.equal((await built).status(), 200);
        const items = page.getByRole("list", { name: "Main track" }).getByRole("listitem");
        const expected = [after.id, ...chosen, before.id, last.id];
        await items.nth(expected.length - 1).waitFor();
        const refs = () => items.evaluateAll((elements) => elements.map((element) => element.getAttribute("data-ref")));
        assert.deepEqual(await refs(), expected);
        assert.match(await items.nth(1).innerText(), /0\.50 s · static/);
        const outOfDate = page.getByTestId("timeline-out-of-date");
        assert.equal(await outOfDate.count(), 0);

        // Choosing fewer images makes it out of date, here and in Export; Rebuild brings it up to date.
        await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", {
          params: { path: { after: after.id, before: before.id } },
          body: { chosen: chosen.slice(0, 1) },
        }));
        await outOfDate.waitFor();
        await page.getByTestId("export-out-of-date").waitFor();
        assert.deepEqual(await refs(), expected, "the saved timeline stays until the rebuild");
        // Render on an out-of-date timeline asks first; declining renders nothing.
        const panel = page.getByTestId("timeline-export");
        await panel.getByTestId("export-plugin").selectOption("render.fake-gif");
        const asked = new Promise<string>((resolve) => page.once("dialog", (dialog) => {
          resolve(dialog.message());
          void dialog.dismiss();
        }));
        await panel.getByTestId("export-render").click();
        assert.match(await asked, /out of date.*Render it as it is\?/);
        assert.equal(await panel.getByTestId("export-job").count(), 0);
        await outOfDate.getByRole("button", { name: "Rebuild", exact: true }).click();
        await outOfDate.waitFor({ state: "detached" });
        await page.getByTestId("export-out-of-date").waitFor({ state: "detached" });
        await items.nth(expected.length - 1).waitFor({ state: "detached" }); // the rebuild drops the image
        await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", {
          params: { path: { after: after.id, before: before.id } },
          body: { chosen },
        }));
        await outOfDate.getByRole("button", { name: "Rebuild", exact: true }).click();
        await outOfDate.waitFor({ state: "detached" });
        await items.nth(expected.length - 1).waitFor();

        await call(env.client.api.POST("/project/close"));
        await page.getByTestId("no-project").waitFor();
        await call(env.client.api.POST("/project/open", { body: { folder } }));
        await page.getByRole("button", { name: "Timeline", exact: true }).click();
        await page.getByRole("button", { name: "Rebuild from cuts and chosen gaps", exact: true }).waitFor();
        assert.deepEqual(await refs(), expected);
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`edits duration, motion, focus and transition and keeps them in project.json (${name})`, { timeout: 60_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { folder, project: { cuts, settings: { fps } } } = await call(env.client.api.GET("/project"));
      const [first, second, third] = cuts;
      assert.ok(first && second && third);
      const saved = async () =>
        (JSON.parse(await readFile(path.join(folder, "project.json"), "utf-8")) as {
          timeline: { ref: string; durationFrames: number; timeFrames: number; motion: string; transition: string; focus?: number[]; edited: string[] }[];
        }).timeline;

      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        await page.getByRole("button", { name: "Timeline", exact: true }).click(); // built on open
        const items = page.getByRole("list", { name: "Main track" }).getByRole("listitem");
        await items.nth(2).waitFor();
        const automatic = await saved();
        assert.deepEqual(automatic.map((item) => item.edited), [[], [], []]);
        await page.getByText("Select an item to set its duration, motion, focus and transition.").waitFor();

        // Duration of the first item (later items move), and motion right after it: the second change
        // is made while the first is saving, and is queued rather than lost.
        await page.getByRole("button", { name: `Select ${first.name ?? first.id}` }).click();
        const inspector = page.getByRole("complementary", { name: "Timeline item" });
        await inspector.getByRole("heading", { name: `Item — ${first.name ?? first.id}` }).waitFor();
        await inspector.getByLabel("Duration in frames").fill("45");
        await inspector.getByLabel("Duration in frames").press("Enter");
        await inspector.getByRole("group", { name: "Motion" }).getByRole("button", { name: "tilt down", exact: true }).click();
        await inspector.getByRole("button", { name: "Reset duration to automatic" }).waitFor();
        await inspector.getByRole("button", { name: "Reset motion to automatic" }).waitFor();
        await items.nth(0).getByText(`${(45 / fps).toFixed(2)} s · tilt down`).waitFor();

        // A duration that is not saved shows the saved one again.
        await inspector.getByLabel("Duration in frames").fill("0");
        await inspector.getByLabel("Duration in frames").blur();
        await page.waitForFunction(() => document.querySelector<HTMLInputElement>('input[aria-label="Duration in frames"]')?.value === "45");

        // Focus.
        const focus = inspector.getByRole("button", { name: /^Set focus/ });
        await page.waitForFunction(() => {
          const image = document.querySelector<HTMLImageElement>(".timeline-focus img");
          return Boolean(image?.complete && image.naturalWidth > 0);
        });
        const box = (await focus.locator("img").boundingBox())!;
        const frame = (await focus.boundingBox())!;
        await focus.click({ position: { x: box.x - frame.x + box.width * 0.25, y: box.y - frame.y + box.height * 0.75 } });
        await inspector.getByRole("button", { name: "Reset focus to automatic" }).waitFor();
        await inspector.getByTestId("timeline-focus-value").getByText("25%, 75%").waitFor();

        // Transition into the third item: it follows its gap directly, so the gap holds it (the one Fill sets).
        await page.getByRole("button", { name: `Select ${third.name ?? third.id}` }).click();
        await inspector.getByRole("heading", { name: `Item — ${third.name ?? third.id}` }).waitFor();
        const source = inspector.getByTestId("timeline-transition-source");
        assert.equal(await source.count(), 0); // the gap holds no transition yet
        const transitionButton = (name: string) => inspector.getByRole("group", { name: "Transition in" }).getByRole("button", { name, exact: true });
        await transitionButton("fade").click();
        await items.nth(2).getByText("fade in").waitFor();
        await inspector.getByTestId("timeline-transition-source").getByText(`from the gap ${second.name ?? second.id} → ${third.name ?? third.id}`).waitFor();
        const gapTransition = async () =>
          (JSON.parse(await readFile(path.join(folder, "project.json"), "utf-8")) as { gaps: { after: string; before: string; transition?: string }[] }).gaps
            .find((gap) => gap.after === second.id && gap.before === third.id)?.transition;
        assert.equal(await gapTransition(), "fade");
        // A plain cut clears the gap's transition (it is not stored as a `cut` that could never be cleared).
        await transitionButton("cut").click();
        await source.waitFor({ state: "detached" });
        await transitionButton("cut").and(page.locator('[aria-pressed="true"]')).waitFor();
        assert.equal(await gapTransition(), undefined);
        await transitionButton("fade").click();
        await source.waitFor();
        assert.equal(await gapTransition(), "fade");

        const edited = await saved();
        assert.deepEqual(
          edited.map((item) => [item.ref, item.durationFrames, item.timeFrames, item.motion, item.transition, item.edited]),
          [
            [first.id, 45, 0, "tilt_down", "cut", ["durationFrames", "motion", "focus"]],
            [second.id, automatic[1]!.durationFrames, 45, "zoom_in", "cut", []],
            [third.id, automatic[2]!.durationFrames, 45 + automatic[1]!.durationFrames, "zoom_in", "fade", []],
          ],
        );
        const [x, y] = edited[0]!.focus!;
        assert.ok(Math.abs(x! - 0.25) < 0.02 && Math.abs(y! - 0.75) < 0.02, `focus ${x}, ${y}`);

        // A rebuild keeps the edits and the selection; reopening shows them.
        const rebuild = async () => {
          const answered = page.waitForResponse((response) => response.url().endsWith("/timeline/build"));
          await page.getByRole("button", { name: "Rebuild from cuts and chosen gaps", exact: true }).click();
          const response = await answered;
          assert.equal(response.status(), 200);
          await page.getByRole("button", { name: "Rebuild from cuts and chosen gaps", exact: true }).waitFor();
          return (await response.json()) as { droppedEdits: { ref: string; edited: string[] }[] };
        };
        const notice = page.getByRole("status").filter({ hasText: "no longer on the timeline" });
        assert.deepEqual((await rebuild()).droppedEdits, []);
        assert.deepEqual(await saved(), edited);
        await inspector.getByRole("heading", { name: `Item — ${third.name ?? third.id}` }).waitFor();
        assert.equal(await notice.count(), 0);
        await call(env.client.api.POST("/project/close"));
        await page.getByTestId("no-project").waitFor();
        await call(env.client.api.POST("/project/open", { body: { folder } }));
        await page.getByRole("button", { name: "Timeline", exact: true }).click();
        await page.getByRole("button", { name: `Select ${first.name ?? first.id}` }).click();
        await inspector.getByRole("group", { name: "Motion" }).getByRole("button", { name: "tilt down", pressed: true }).waitFor();

        // Back to automatic.
        await inspector.getByRole("button", { name: "Reset all to automatic" }).click();
        await inspector.getByRole("button", { name: "Reset all to automatic" }).waitFor({ state: "detached" });
        await inspector.getByTestId("timeline-focus-value").getByText("centre").waitFor();
        assert.deepEqual((await saved())[0], { ...automatic[0], edited: [] });

        // A rebuild that removes an edited item says so.
        const pick = "gaps/pick.png";
        await copyFile(path.join(folder, first.src), path.join(folder, pick));
        const choose = (chosen: string[]) =>
          call(env.client.api.PUT("/gaps/{after}/{before}/chosen", { params: { path: { after: first.id, before: second.id } }, body: { chosen } }));
        await choose([pick]);
        await rebuild();
        await page.getByRole("button", { name: "Select pick.png" }).click();
        await inspector.getByLabel("Duration in frames").fill("20");
        await inspector.getByLabel("Duration in frames").press("Enter");
        await inspector.getByRole("button", { name: "Reset duration to automatic" }).waitFor();
        await choose([]);
        assert.deepEqual((await rebuild()).droppedEdits, [{ ref: pick, edited: ["durationFrames"] }]);
        await notice.getByText(/no longer on the timeline: pick\.png \(duration\)/).waitFor();
        await page.getByText("Select an item to set its duration, motion, focus and transition.").waitFor();
        await notice.getByRole("button", { name: "Dismiss" }).click();
        await notice.waitFor({ state: "detached" });
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}

/** A solid PNG of `rgb`, 40×60 like the harness cuts. */
async function writeSolid(file: string, rgb: [number, number, number]): Promise<void> {
  const png = new PNG({ width: 40, height: 60 });
  for (let p = 0; p < 40 * 60; p++) png.data.set([...rgb, 255], p * 4);
  await writeFile(file, PNG.sync.write(png));
}

/** Harness cut colours (`writeImages`): cut i is ((i·37) % 256, (i·91) % 256, (i·151) % 256). */
const cutColour = (i: number) => [(i * 37) % 256, (i * 91) % 256, (i * 151) % 256];

for (const name of browserNames) {
  test(`previews the saved timeline: plays items in order with motion and fade (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    let page: Page | undefined;
    try {
      await projectWithCuts(env, 3);
      const { folder, project: { cuts, settings: { fps } } } = await call(env.client.api.GET("/project"));
      const [c1, c2, c3] = cuts;
      assert.ok(c1 && c2 && c3);
      const gapColour: [number, number, number] = [240, 200, 40];
      await mkdir(path.join(folder, "gaps"), { recursive: true });
      await writeSolid(path.join(folder, "gaps/key.png"), gapColour);
      // A short sample timeline, written while the project is closed: the timeline editor is.
      const d = 9;
      const sample = [
        { ref: c1.id, durationFrames: d, motion: "zoom_in", transition: "cut", timeFrames: 0 },
        { ref: "gaps/key.png", durationFrames: d, motion: "static", transition: "fade", timeFrames: d },
        { ref: c2.id, durationFrames: d, motion: "tilt_down", transition: "cut", timeFrames: 2 * d },
        { ref: c3.id, durationFrames: d, motion: "pan_rtl", transition: "zoom", timeFrames: 3 * d },
      ];
      await call(env.client.api.POST("/project/close"));
      const file = path.join(folder, "project.json");
      const saved = JSON.parse(await readFile(file, "utf8")) as { timeline: unknown };
      saved.timeline = sample;
      await writeFile(file, JSON.stringify(saved, null, 2));
      await call(env.client.api.POST("/project/open", { body: { folder } }));

      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        page = await openUi(browser, env);
        // Save a non-initial workspace (Arrange) so reload deterministically proves useResumeView ran before clicking Timeline.
        await page.getByTestId("workspace-arrange").click();
        await page.getByTestId("cut-count").waitFor();
        const savedViewDeadline = Date.now() + 10_000;
        for (;;) {
          const views: unknown = (await call(env.client.api.GET("/settings"))).values[PROJECT_VIEWS_KEY];
          if (isProjectViews(views) && viewFor(views, folder)?.workspace === "arrange") break;
          assert.ok(Date.now() < savedViewDeadline, "the core did not save the Arrange view");
          await new Promise((r) => setTimeout(r, 50));
        }
        // Count decoded bitmaps and their release, to check the preview frees what it decoded.
        await page.addInitScript(() => {
          const decode = globalThis.createImageBitmap.bind(globalThis);
          const counts = { created: 0, closed: 0 };
          (globalThis as { __bitmaps?: typeof counts }).__bitmaps = counts;
          globalThis.createImageBitmap = ((...args: Parameters<typeof createImageBitmap>) => decode(...args).then((bitmap) => {
            counts.created++;
            const close = bitmap.close.bind(bitmap);
            bitmap.close = () => {
              counts.closed++;
              close();
            };
            return bitmap;
          })) as typeof createImageBitmap;
        });
        await page.reload();
        await page.locator("[data-testid=workspace-arrange][aria-pressed=true]").waitFor();
        const widths = new Set<number>();
        page.on("request", (request) => {
          const url = new URL(request.url());
          if (url.pathname.startsWith("/img/")) widths.add(Number(url.searchParams.get("w")));
        });
        await page.getByRole("button", { name: "Timeline", exact: true }).click();
        const canvas = page.getByLabel("Timeline preview");
        await canvas.locator("xpath=self::*[@data-drawn='0']").waitFor();
        const total = 4 * d;
        await page.getByLabel("Preview time").getByText(`/ 0:01.${String(total - fps).padStart(2, "0")}`).waitFor();

        // Play: every item appears in timeline order and playback stops on the last frame.
        const observed = await canvas.evaluate((element, last) => new Promise<string[]>((resolve, reject) => {
          const refs = [element.getAttribute("data-ref") ?? ""];
          const timeout = window.setTimeout(() => reject(new Error(`playback stalled after ${refs.join(", ")}`)), 10_000);
          const observer = new MutationObserver(() => {
            const ref = element.getAttribute("data-ref") ?? "";
            if (ref !== refs.at(-1)) refs.push(ref);
            if (element.getAttribute("data-frame") !== String(last)) return;
            observer.disconnect();
            window.clearTimeout(timeout);
            resolve(refs);
          });
          observer.observe(element, { attributes: true, attributeFilter: ["data-ref", "data-frame"] });
          document.querySelector<HTMLButtonElement>(".timeline-preview-controls button.primary")!.click();
        }), total - 1);
        assert.deepEqual(observed, sample.map(({ ref }) => ref));
        await page.getByRole("button", { name: "Play", exact: true }).waitFor();
        const clips = page.getByRole("list", { name: "Main track" }).getByRole("listitem");
        assert.equal(await clips.nth(3).getAttribute("aria-current"), "true");
        assert.equal(await clips.nth(0).getAttribute("aria-current"), null);

        const pixelAt = async (frame: number) => {
          await page!.getByLabel("Preview position").fill(String(frame));
          await canvas.locator(`xpath=self::*[@data-drawn='${frame}']`).waitFor();
          return canvas.evaluate((element: HTMLCanvasElement) => [...element.getContext("2d")!
            .getImageData(Math.floor(element.width / 2), Math.floor(element.height / 2), 1, 1).data].slice(0, 3));
        };
        const near = (actual: number[], expected: number[], what: string) =>
          assert.ok(actual.every((v, i) => Math.abs(v - expected[i]!) <= 4), `${what}: ${actual.join(",")} vs ${expected.join(",")}`);

        // Fade into the gap image: frame 2 of a 6-frame fade (render.fake-gif's default) blends 3/7 of the new image.
        const alpha = 3 / 7;
        near(await pixelAt(d + 2), cutColour(0).map((v, i) => v * (1 - alpha) + gapColour[i]! * alpha), "fade");
        assert.match(await page.getByText(/key\.png · static · fade/).innerText(), /fade/);
        near(await pixelAt(2 * d + 4), cutColour(1), "tilt_down cut");
        near(await pixelAt(total - 1), cutColour(2), "pan_rtl end");

        // Item buttons jump between item starts; Space on the stage plays and pauses.
        await page.getByRole("button", { name: "Go to start" }).click();
        await canvas.locator("xpath=self::*[@data-frame='0']").waitFor();
        await page.getByRole("button", { name: "Next item" }).click();
        await canvas.locator(`xpath=self::*[@data-frame='${d}']`).waitFor();
        await page.getByRole("button", { name: "Previous item" }).click();
        await canvas.locator("xpath=self::*[@data-frame='0']").waitFor();
        await page.getByLabel("Preview stage, Space plays or pauses").press(" ");
        await page.getByRole("button", { name: "Pause", exact: true }).waitFor();
        await page.getByLabel("Preview stage, Space plays or pauses").press(" ");
        await page.getByRole("button", { name: "Play", exact: true }).waitFor();

        // Space is ignored when held down (key repeat), with a modifier, and on the scrubber or the Loop checkbox.
        const stageBox = page.getByLabel("Preview stage, Space plays or pauses");
        const playButton = page.getByRole("button", { name: "Play", exact: true });
        await stageBox.focus();
        await page.keyboard.down(" ");
        await page.getByRole("button", { name: "Pause", exact: true }).waitFor();
        await page.keyboard.down(" "); // auto-repeat
        await page.keyboard.down(" ");
        await page.keyboard.up(" ");
        await page.waitForTimeout(200);
        assert.equal(await page.getByRole("button", { name: "Pause", exact: true }).count(), 1, "a held Space keeps playing");
        await stageBox.press(" ");
        await playButton.waitFor();
        await stageBox.press("Shift+ ");
        const loopBox = page.getByLabel("Loop");
        await page.getByLabel("Preview position").press(" ");
        await loopBox.press(" ");
        await page.waitForTimeout(200);
        assert.equal(await playButton.count(), 1, "Space with Shift, on the scrubber or on Loop does not play");
        assert.equal(await loopBox.isChecked(), true, "Space still toggles the Loop checkbox itself");

        // Next item keeps keyboard focus at the last item (aria-disabled, not disabled).
        const next = page.getByRole("button", { name: "Next item" });
        await next.focus();
        for (let i = 0; i < 4; i++) await page.keyboard.press("Enter");
        await canvas.locator(`xpath=self::*[@data-frame='${3 * d}']`).waitFor();
        assert.equal(await next.getAttribute("aria-disabled"), "true");
        assert.equal(await next.evaluate((element) => element === document.activeElement), true);

        // Loop: the first item stays decoded across the wrap, so the wrap never waits for it (no black frames).
        await page.getByRole("button", { name: "Go to start" }).click();
        await canvas.locator("xpath=self::*[@data-drawn='0']").waitFor();
        let firstItemRequests = 0;
        page.on("request", (request) => {
          if (new URL(request.url()).pathname === `/img/cut/${c1.id}`) firstItemRequests++;
        });
        const wrapped = await canvas.evaluate((element) => new Promise<string[]>((resolve, reject) => {
          const refs = [element.getAttribute("data-ref") ?? ""];
          const timeout = window.setTimeout(() => reject(new Error(`loop stalled after ${refs.join(", ")}`)), 10_000);
          let wrappedOnce = false;
          let previous = Number(element.getAttribute("data-frame"));
          const observer = new MutationObserver(() => {
            const ref = element.getAttribute("data-ref") ?? "";
            if (ref !== refs.at(-1)) refs.push(ref);
            const frame = Number(element.getAttribute("data-frame"));
            if (frame < previous) wrappedOnce = true;
            previous = frame;
            if (!wrappedOnce || refs.length < 6) return;
            observer.disconnect();
            window.clearTimeout(timeout);
            document.querySelector<HTMLButtonElement>(".timeline-preview-controls button.primary")!.click();
            resolve(refs);
          });
          observer.observe(element, { attributes: true, attributeFilter: ["data-ref", "data-frame"] });
          document.querySelector<HTMLButtonElement>(".timeline-preview-controls button.primary")!.click();
        }));
        assert.deepEqual(wrapped, [...sample.map(({ ref }) => ref), sample[0]!.ref, sample[1]!.ref]);
        await playButton.waitFor();
        assert.equal(firstItemRequests, 0, "the first item was not evicted and fetched again at the wrap");

        // Leaving the Timeline workspace releases every decoded bitmap.
        await page.getByRole("button", { name: "Arrange", exact: true }).click();
        await canvas.waitFor({ state: "detached" });
        const bitmaps = await page.evaluate(() => (globalThis as unknown as { __bitmaps: { created: number; closed: number } }).__bitmaps);
        assert.ok(bitmaps.created > 0);
        assert.equal(bitmaps.closed, bitmaps.created, "every decoded bitmap is closed");

        assert.ok(widths.size > 0, "expected image requests");
        assert.ok([...widths].every((w) => w > 0 && w <= 1024), `size-aware preview requests: ${[...widths].join(",")}`);
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
