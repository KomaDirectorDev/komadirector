/**
 * The timeline says that it is out of date after Make key and after the Undo of a removal (#129), and a change that
 * the keys do not allow until the next build says what to do.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { copyFile } from "node:fs/promises";
import path from "node:path";
import { afterEach, test } from "node:test";
import type { Page } from "playwright-core";
import { BROWSERS, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv } from "./harness.ts";

let current: Page | undefined;
afterEach(saveOnFailure(() => current, "timeline-out-of-date"));

const items = (page: Page) => page.getByRole("list", { name: "Main track" }).getByRole("listitem");

for (const name of browserNames) {
  test(`after Make key the timeline asks for a rebuild, and so does a refused duration (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { folder, project: { cuts } } = await call(env.client.api.GET("/project"));
      const chosen = ["gaps/a.png", "gaps/b.png", "gaps/c.png"];
      for (const candidate of chosen) await copyFile(path.join(folder, cuts[0]!.src), path.join(folder, candidate));
      await call(env.client.api.PUT("/gaps/{after}/{before}/chosen", { params: { path: { after: "c001", before: "c002" } }, body: { chosen } }));
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      const timeline = async () => (await call(env.client.api.GET("/project"))).project.timeline;
      const built = await timeline();

      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;
        await settleShownGap(env, page);
        await page.getByTestId("chosen-item").nth(2).getByRole("button").first().click();
        await page.getByLabel("Key frame").fill("1");
        await page.getByRole("button", { name: "Make key" }).click();
        await page.locator('[data-testid="key-marker"]').waitFor();

        await page.getByTestId("workspace-timeline").click();
        const outOfDate = page.getByTestId("timeline-out-of-date");
        await outOfDate.waitFor();
        await page.getByTestId("export-out-of-date").waitFor();

        // Shorter than before, with the key still at frame 1: refused in words that name the way out.
        await page.getByRole("button", { name: "Select b.png" }).click();
        const duration = page.getByLabel("Duration in frames");
        await duration.fill("10");
        await duration.press("Enter");
        const refusal = page.getByRole("alert").filter({ hasText: "Rebuild the timeline, then make this change again." });
        await refusal.waitFor();
        assert.doesNotMatch(await refusal.innerText(), /offset|k0001/);
        assert.deepEqual(await timeline(), built, "nothing was changed");

        await outOfDate.getByRole("button", { name: "Rebuild", exact: true }).click();
        await outOfDate.waitFor({ state: "detached" });
        await refusal.waitFor({ state: "detached" });
        await duration.fill("5");
        await duration.press("Enter");
        await page.getByRole("button", { name: "Reset duration to automatic" }).waitFor();
        assert.equal((await timeline()).find((item) => item.ref === "gaps/b.png")?.durationFrames, 5);
        assert.equal(await outOfDate.count(), 0);
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });

  test(`the Undo of a removal marks the timeline when it lacks a transition (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 3);
      const { folder } = await call(env.client.api.GET("/project"));
      await call(env.client.api.PUT("/gaps/{after}/{before}/transition", { params: { path: { after: "c002", before: "c003" } }, body: { transition: "fade" } }));
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));

      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;
        await settleShownGap(env, page);
        const outOfDate = page.getByTestId("timeline-out-of-date");
        const cell = page.locator('[data-testid=cut-cell][data-index="1"]');
        const count = (n: number) => page.getByTestId("cut-count").filter({ hasText: `${n} cuts` }).waitFor();
        const remove = async () => {
          await page.getByTestId("workspace-arrange").click();
          await count(3);
          await cell.click();
          await page.keyboard.press("Delete");
          await count(2);
        };
        const undo = async () => {
          await page.getByTestId("removal-undo").click();
          await count(3);
          await page.getByTestId("workspace-timeline").click();
          await items(page).nth(2).waitFor();
        };

        // Straight back to the state of the last build: no mark.
        await remove();
        await undo();
        await items(page).nth(2).getByText("fade in").waitFor();
        assert.equal(await outOfDate.count(), 0);

        // With a rebuild in between, the transition is back in its gap but not on the timeline.
        await remove();
        await page.getByTestId("workspace-timeline").click();
        await outOfDate.getByRole("button", { name: "Rebuild", exact: true }).click();
        await outOfDate.waitFor({ state: "detached" });
        await page.getByTestId("workspace-arrange").click();
        await undo();
        await outOfDate.waitFor();
        assert.equal(await items(page).getByText("fade in").count(), 0);
        await outOfDate.getByRole("button", { name: "Rebuild", exact: true }).click();
        await items(page).nth(2).getByText("fade in").waitFor();
        await outOfDate.waitFor({ state: "detached" });
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
