/**
 * The line beside Make key's frame field: what is missing while the button is off, the length of the gap when it
 * is known, and how much longer the gap gets when it is not. What it says about the length is compared with the
 * timeline the core builds.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import type { Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv } from "./harness.ts";

let current: Page | undefined;
afterEach(saveOnFailure(() => current, "key-frame-hint"));

/** Shows a gap and accepts a new candidate in it. */
async function acceptCandidate(env: Env, page: Page, gap: string): Promise<void> {
  await page.locator(`[data-testid="gap-row"][data-gap-key="${gap}"]`).getByTestId("gap-select").click();
  await page.getByTestId("staging-empty").waitFor();
  await page.locator(`[data-testid="gap-row"][data-gap-key="${gap}"][data-active="true"]`).waitFor();
  await settleShownGap(env, page); // the gap's class adds lines above Generate and moves it from under the click
  await page.getByTestId("generate-btn").click();
  await page.getByTestId("candidate-item").first().waitFor({ timeout: 20_000 });
  await page.getByTestId("candidate-accept").click();
  await page.getByTestId("chosen-item").waitFor();
}

/** Builds the timeline and returns the frames between two neighbouring cuts. */
async function builtLength(env: Env, after: string, before: string): Promise<number> {
  const { folder } = await call(env.client.api.GET("/project"));
  await call(env.client.api.POST("/timeline/build", { body: { folder } }));
  const { timeline } = (await call(env.client.api.GET("/project"))).project;
  // A held cut is a second item of the same cut, so the gap starts after the first one.
  const left = timeline.find((item) => item.ref === after)!;
  return timeline.find((item) => item.ref === before)!.timeFrames - left.timeFrames - left.durationFrames;
}

/** Accepts the second candidate of the gap shown as well, so that two images share its frames. */
async function acceptSecond(page: Page): Promise<void> {
  await page.getByTestId("candidate-item").nth(1).click();
  await page.getByTestId("candidate-accept").click();
  await page.getByTestId("chosen-item").nth(1).waitFor();
}

for (const name of browserNames) {
  test(`Make key says what is missing and how long the gap gets (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { fps } = (await call(env.client.api.GET("/project"))).project.settings;
      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;
        const field = page.getByLabel("Key frame");
        const button = page.getByRole("button", { name: "Make key" });
        const says = (text: string) => page.getByTestId("key-frame-hint").getByText(text, { exact: true }).waitFor({ timeout: 5_000 });

        // Before the timeline was ever built the length is not known.
        await acceptCandidate(env, page, "c001->c002");
        assert.equal(await field.inputValue(), "");
        assert.equal(await button.isDisabled(), true);
        const before = "Type the frame where the key starts, 1 or more. The length of the gap is not known yet: open Timeline to set it.";
        await says(before);
        await field.fill("0");
        await says(before);
        assert.equal(await button.isDisabled(), true);
        const longer = `This makes the gap 60 frames (${(60 / fps).toFixed(1)} s) longer: c001 is held until the key.`;
        await field.fill("60");
        await says(longer);
        assert.equal(await button.isEnabled(), true);

        // Timeline builds it: the length is known, and a frame outside is refused with the reason.
        await page.getByTestId("workspace-timeline").click();
        await page.getByTestId("timeline-export").waitFor();
        await page.locator(".timeline-clip").nth(3).waitFor();
        await page.getByTestId("workspace-fill").click();
        const length = await builtLength(env, "c001", "c002");
        await says(`The gap is ${length} frames long.`);
        assert.equal(await field.inputValue(), String(Math.floor(length / 2)));
        await field.fill("60");
        await says(`The gap is ${length} frames long: type a frame from 1 to ${length - 1}.`);
        assert.equal(await button.isDisabled(), true);

        // An image accepted after the build: not known again. The gap gets as much longer as the line says.
        await acceptCandidate(env, page, "c002->c003");
        await says("Type the frame where the key starts, 1 or more. The length of the gap is not known yet: rebuild the timeline to set it.");
        const without = await builtLength(env, "c002", "c003");
        await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", { params: { path: { after: "c002", before: "c003" } }, body: { chosen: [] } }));
        await builtLength(env, "c002", "c003");
        await page.getByTestId("chosen-empty").waitFor();
        await page.getByTestId("candidate-accept").click();
        await field.fill("60");
        await says(longer.replace("c001", "c002"));
        await button.click();
        await page.locator('[data-testid="key-marker"]').waitFor();
        assert.equal(await builtLength(env, "c002", "c003"), without + 60);
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`Make key promises no length that the next build does not keep (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;
        const field = page.getByLabel("Key frame");
        const button = page.getByRole("button", { name: "Make key" });
        const says = (text: string) => page.getByTestId("key-frame-hint").getByText(text, { exact: true }).waitFor({ timeout: 5_000 });

        // Two images in the first gap: with the first one as a key on the last frame, no frame is left for the second.
        await acceptCandidate(env, page, "c001->c002");
        await acceptSecond(page);
        const length = await builtLength(env, "c001", "c002");
        await page.getByTestId("chosen-item").first().getByRole("button").first().click();
        await field.fill(String(length - 2));
        await says(`The gap is ${length} frames long.`);
        await field.fill(String(length - 1));
        await says(`The gap is ${length} frames long now. It can get longer when one side of a key has more images than frames, as here.`);

        // A transition chosen after the build: the saved length only limits the frame.
        const fade = "The timeline plays a fade transition here; the key is kept but not played.";
        const transition = page.getByTestId("gap-transition-select");
        await transition.selectOption("fade");
        await says(fade);
        await field.fill(String(length));
        await says(`Type a frame from 1 to ${length - 1}. ${fade}`);
        assert.equal(await button.isDisabled(), true);
        await transition.selectOption("");
        await says(`The gap is ${length} frames long: type a frame from 1 to ${length - 1}.`);

        await field.fill(String(length - 1));
        await button.click();
        await page.locator('[data-testid="key-marker"]').waitFor();
        const grown = await builtLength(env, "c001", "c002");
        assert.ok(grown > length, `${grown} frames after ${length}`);

        // With the transition the key is kept, and the built timeline has no frames between the cuts.
        await transition.selectOption("fade");
        await page.getByTestId("gap-transition-note").waitFor();
        assert.equal(await builtLength(env, "c001", "c002"), 0);
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
