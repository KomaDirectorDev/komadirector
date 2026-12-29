// Motion clip end-to-end test (FR-15) across Chromium and WebKit: make a clip for a gap with the fake
// fixed-size motion plugin from the Fill inspector, see its native size and frame range, play the clip, and
// fill the gap with it. The clip must not show up as a still candidate, and the choice must reach the core.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

for (const name of browserNames) {
  describe(`motion clip (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `motion clip (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("fill-workspace").waitFor();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("makes a clip for the gap, plays it and fills the gap with it", async () => {
      const panel = page.getByTestId("clip-panel");
      await panel.waitFor();
      await page.getByTestId("motion-plugin-select").selectOption("motion.fake-fixed-size");
      assert.equal(await page.getByTestId("motion-limits").textContent(), "Native: 64×40 (8:5) · 2–16 frames · 8 fps");
      assert.equal(await page.getByTestId("clip-frames").inputValue(), "8", "one second at the model's 8 fps");

      // A frame count above the model's maximum is clamped, never sent.
      await page.getByTestId("clip-frames").fill("40");
      await page.getByTestId("clip-frames").blur();
      assert.equal(await page.getByTestId("clip-frames").inputValue(), "16");
      await page.getByTestId("clip-frames").fill("6");
      await page.getByTestId("make-clip-btn").click();

      const item = page.getByTestId("clip-item");
      await item.waitFor({ timeout: 15_000 });
      const clipPath = await item.getAttribute("data-path");
      assert.match(clipPath ?? "", /^runs\/[^/]+\/clip\.gif$/);
      const player = item.getByTestId("clip-player");
      assert.match((await player.getAttribute("src")) ?? "", /\/clip\/file\/runs\/.+\/clip\.gif\?token=/);
      await page.waitForFunction(
        () => (document.querySelector("[data-testid=clip-item] [data-testid=clip-player]") as HTMLImageElement | null)?.naturalWidth === 64,
      );
      // A clip is not a still candidate.
      await page.getByTestId("staging-empty").waitFor();

      await item.getByTestId("use-clip-btn").click();
      await page.getByTestId("gap-clip").waitFor();
      await page.getByTestId("clip-in-use").waitFor();
      assert.equal(
        await page.getByTestId("gap-clip-meta").textContent(),
        "motion.fake-fixed-size@1.0.0 · 6 frames · 8 fps · 64×40",
      );
      const project = (await call(env.client.api.GET("/project"))).project;
      const gap = project.gaps.find((g) => g.after === "c001" && g.before === "c002");
      assert.equal(gap?.clip?.path, clipPath);
      assert.equal(gap?.clip?.frames, 6);

      await page.getByTestId("remove-clip-btn").click();
      await page.getByTestId("use-clip-btn").waitFor();
      assert.equal(await page.getByTestId("gap-clip").count(), 0);
    });

    test("upscales the clip for export and places it on the timeline with a fit", async () => {
      await page.getByTestId("use-clip-btn").first().click();
      await page.getByTestId("gap-clip").waitFor();
      const { settings } = (await call(env.client.api.GET("/project"))).project;
      // Asked for the size the 64×40 clip is drawn at: contained in the project frame.
      const scale = Math.min(settings.width / 64, settings.height / 40);
      const asked = `${Math.round(64 * scale)}×${Math.round(40 * scale)}`;
      await page.getByTestId("upscale-plugin-select").selectOption("upscale.fake-lanczos");
      assert.equal(await page.getByTestId("upscale-clip-btn").textContent(), `Upscale to ${asked}`);
      await page.getByTestId("upscale-clip-btn").click();
      const copy = page.getByTestId("upscale-item");
      await copy.waitFor({ timeout: 15_000 });
      // An upscaled copy is neither a motion clip of the gap nor a still candidate.
      assert.equal(await page.getByTestId("clip-item").count(), 1);
      await page.getByTestId("staging-empty").waitFor();
      await copy.getByTestId("use-upscale-btn").click();
      await page.getByTestId("upscale-in-use").waitFor();
      const gap = (await call(env.client.api.GET("/project"))).project.gaps.find((g) => g.after === "c001" && g.before === "c002");
      assert.equal(gap?.clip?.upscaled?.path, await copy.getAttribute("data-path"));

      // On the timeline the clip is its own item, with a fit and timing instead of motion and focus.
      await page.getByRole("button", { name: "Timeline", exact: true }).click();
      const clipItem = page.locator(".timeline-track [data-kind=clip]");
      await clipItem.waitFor();
      assert.equal(await clipItem.getAttribute("data-ref"), gap?.clip?.path);
      assert.match(await clipItem.innerText(), /clip · contain/);
      await clipItem.getByRole("button").click();
      const inspector = page.getByRole("complementary", { name: "Timeline item" });
      await inspector.getByTestId("timeline-clip-info").waitFor();
      assert.match((await inspector.getByTestId("timeline-clip-info").textContent()) ?? "", /upscaled to 256×160/);
      assert.equal(await inspector.locator("[data-field=motion]").count(), 0);
      assert.equal(await inspector.locator("[data-field=focus]").count(), 0);
      await inspector.locator("[data-field=fit]").getByRole("button", { name: "cover", exact: true }).click();
      await page.waitForFunction(() => document.querySelector(".timeline-track [data-kind=clip]")?.textContent?.includes("clip · cover"));
      const item = (await call(env.client.api.GET("/project"))).project.timeline.find((entry) => entry.kind === "clip");
      assert.equal(item?.fit, "cover");
      assert.deepEqual(item?.edited, ["fit"]);

      // The preview plays the clip's own frames: step to the clip item, then frame by frame.
      const timeline = (await call(env.client.api.GET("/project"))).project.timeline;
      const at = timeline.findIndex((entry) => entry.kind === "clip");
      const duration = timeline[at]!.durationFrames;
      const stage = page.getByLabel("Timeline preview");
      for (let i = 0; i < at; i++) await page.getByRole("button", { name: "Next item" }).click();
      await page.waitForFunction((n) => document.querySelector(".timeline-preview-stage")?.getAttribute("data-item") === String(n), at);
      const clipFrameAt = async (expected: number) => {
        await page.waitForFunction((n) => document.querySelector(".timeline-preview-stage")?.getAttribute("data-clip-frame") === String(n), expected);
        assert.equal(await stage.getAttribute("data-clip-frame"), String(expected));
      };
      await clipFrameAt(0);
      assert.match((await page.locator(".timeline-preview-item").textContent()) ?? "", /clip · cover · stretch/);
      const steps = duration - 1;
      await page.getByLabel("Preview position").focus();
      for (let i = 0; i < steps; i++) await page.keyboard.press("ArrowRight");
      // Stretch: the item's last frame shows the clip's last frame.
      await clipFrameAt((gap?.clip?.frames ?? 0) - 1);
      await page.getByRole("button", { name: "Fill", exact: true }).click();
      await page.getByTestId("fill-workspace").waitFor();
    });
  });
}
