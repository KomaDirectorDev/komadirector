/**
 * Fill child gaps created by Make key: child and grandchild gaps are listed nested
 * under their parent in the cut strip, selectable with their own endpoints, staging tray,
 * intent, candidate generation/acceptance, nested Make key, and survive project reopen.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import type { Locator, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

// Keep generation and prompt helpers deterministic even when GEMINI_API_KEY is set on the machine.
delete process.env.GEMINI_API_KEY;

let current: Page | undefined;
afterEach(saveOnFailure(() => current, "child-gaps"));

const gapRow = (page: Page, afterId: string, beforeId: string): Locator =>
  page.locator(`[data-testid="gap-row"][data-gap-key="${afterId}->${beforeId}"]`);

async function gapTreeRows(page: Page): Promise<[string, string][]> {
  return page.getByTestId("gap-row").evaluateAll((els) =>
    els.map((el) => [el.getAttribute("data-gap-key") ?? "", el.getAttribute("data-gap-depth") ?? ""]),
  );
}

async function generateAndAcceptFirst(page: Page, seed: string): Promise<string> {
  await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
  const advancedHidden = await page.getByTestId("fill-advanced-settings").isHidden();
  if (advancedHidden) await page.getByTestId("fill-advanced-toggle").click();
  await page.getByTestId("generate-count").fill("2");
  await page.getByTestId("generate-seed").fill(seed);
  await page.getByTestId("fill-advanced-toggle").click();

  await page.getByTestId("generate-btn").click();
  const firstCandidate = page.getByTestId("candidate-item").first();
  await firstCandidate.waitFor({ timeout: 20_000 });
  const candidatePath = await firstCandidate.getAttribute("data-path");
  assert.ok(candidatePath, "generated candidate must have a path");

  await page.getByTestId("candidate-accept").click();
  await page.locator(`[data-testid="chosen-item"][data-path="${candidatePath}"]`).waitFor({ timeout: 10_000 });
  return candidatePath;
}

async function waitForRememberedGap(env: Env, folder: string, expected: [string, string]): Promise<void> {
  const deadline = Date.now() + 10_000;
  for (;;) {
    const views = (await call(env.client.api.GET("/settings"))).values["ui.projectViews"] as Record<string, { gap?: [string, string] | null }> | undefined;
    const gap = views?.[folder]?.gap;
    if (gap && gap[0] === expected[0] && gap[1] === expected[1]) return;
    if (Date.now() > deadline) assert.fail(`remembered gap stayed ${JSON.stringify(gap)}, expected ${JSON.stringify(expected)}`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

async function waitForLoadedStageImages(page: Page): Promise<void> {
  const imgs = page.locator(".side-by-side .stage-pane img");
  await imgs.nth(1).waitFor({ timeout: 10_000 });
  const deadline = Date.now() + 10_000;
  for (;;) {
    const loaded = await imgs.evaluateAll((els) =>
      els.length >= 2 && els.every((el) => (el as HTMLImageElement).complete && (el as HTMLImageElement).naturalWidth > 0),
    );
    if (loaded) return;
    if (Date.now() > deadline) assert.fail("endpoint stage images did not finish loading");
    await new Promise((r) => setTimeout(r, 50));
  }
}

for (const name of browserNames) {
  test(`Fill lists and edits nested child and grandchild gaps created by Make key (${name})`, { timeout: 120_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 2);
      const { folder } = await call(env.client.api.GET("/project"));
      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;
        await page.getByTestId("fill-workspace").waitFor();

        // 1. Root gap: generate and accept a candidate.
        await gapRow(page, "c001", "c002").waitFor();
        await generateAndAcceptFirst(page, "101");

        // 2. Make a key from the chosen candidate.
        await page.getByLabel("Key frame").fill("15");
        await page.getByRole("button", { name: "Make key" }).click();
        await page.locator('[data-testid="key-marker"][data-key="k0001"]').waitFor({ timeout: 10_000 });

        // 3. Gap list shows both child gaps nested under the root gap.
        await gapRow(page, "c001", "k0001").waitFor();
        await gapRow(page, "k0001", "c002").waitFor();
        assert.deepEqual(await gapTreeRows(page), [
          ["c001->c002", "0"],
          ["c001->k0001", "1"],
          ["k0001->c002", "1"],
        ]);

        // 4a. Select left child gap (c001 -> k0001): endpoints, empty staging, own intent, generate & accept.
        await gapRow(page, "c001", "k0001").getByTestId("gap-select").click();
        await gapRow(page, "c001", "k0001").and(page.locator('[data-active="true"]')).waitFor();
        await page.getByTestId("active-gap-title").filter({ hasText: /img001\.png → k0001/ }).waitFor();
        await waitForLoadedStageImages(page);
        await page.getByTestId("staging-empty").waitFor();

        const intentDescription = page.getByTestId("intent-card").getByLabel("Description");
        assert.equal(await intentDescription.inputValue(), "");
        await intentDescription.fill("left child motion");
        await page.getByTestId("intent-card").getByRole("button", { name: "Save intent" }).click();
        await page.getByTestId("intent-card").getByRole("button", { name: "Save intent" }).and(page.locator(":disabled")).waitFor();

        const leftChosen = await generateAndAcceptFirst(page, "202");
        await gapRow(page, "c001", "k0001").getByTestId("gap-status").filter({ hasText: "✓1" }).waitFor();

        // 4b. Select right child gap (k0001 -> c002): endpoints, empty staging, own intent, generate & accept.
        await gapRow(page, "k0001", "c002").getByTestId("gap-select").click();
        await gapRow(page, "k0001", "c002").and(page.locator('[data-active="true"]')).waitFor();
        await page.getByTestId("active-gap-title").filter({ hasText: /k0001 → img002\.png/ }).waitFor();
        await waitForLoadedStageImages(page);
        await page.getByTestId("staging-empty").waitFor();
        assert.equal(await intentDescription.inputValue(), "", "right child gap starts with its own empty intent");
        await intentDescription.fill("right child motion");
        await page.getByTestId("intent-card").getByRole("button", { name: "Save intent" }).click();
        await page.getByTestId("intent-card").getByRole("button", { name: "Save intent" }).and(page.locator(":disabled")).waitFor();

        const rightChosen = await generateAndAcceptFirst(page, "303");
        await gapRow(page, "k0001", "c002").getByTestId("gap-status").filter({ hasText: "✓1" }).waitFor();

        // 5. Make a nested key in the left child gap and verify its two grandchild gaps appear.
        await gapRow(page, "c001", "k0001").getByTestId("gap-select").click();
        await gapRow(page, "c001", "k0001").and(page.locator('[data-active="true"]')).waitFor();
        await page.locator(`[data-testid="chosen-item"][data-path="${leftChosen}"]`).waitFor();
        assert.equal(await intentDescription.inputValue(), "left child motion");

        await page.getByLabel("Key frame").fill("6");
        await page.getByRole("button", { name: "Make key" }).click();
        await page.locator('[data-testid="key-marker"][data-key="k0002"]').waitFor({ timeout: 10_000 });

        await gapRow(page, "c001", "k0002").waitFor();
        await gapRow(page, "k0002", "k0001").waitFor();
        assert.deepEqual(await gapTreeRows(page), [
          ["c001->c002", "0"],
          ["c001->k0001", "1"],
          ["c001->k0002", "2"],
          ["k0002->k0001", "2"],
          ["k0001->c002", "1"],
        ]);

        // Select a grandchild gap whose endpoints are both keys (k0002 -> k0001), generate and accept.
        await gapRow(page, "k0002", "k0001").getByTestId("gap-select").click();
        await gapRow(page, "k0002", "k0001").and(page.locator('[data-active="true"]')).waitFor();
        await page.getByTestId("active-gap-title").filter({ hasText: /k0002 → k0001/ }).waitFor();
        await waitForLoadedStageImages(page);
        await page.getByTestId("staging-empty").waitFor();
        const grandChosen = await generateAndAcceptFirst(page, "404");
        await gapRow(page, "k0002", "k0001").getByTestId("gap-status").filter({ hasText: "✓1" }).waitFor();

        // 6. Reopen the project and assert the tree, active grandchild selection, and chosen candidates survive.
        await waitForRememberedGap(env, folder, ["k0002", "k0001"]);
        await call(env.client.api.POST("/project/close"));
        await call(env.client.api.POST("/project/open", { body: { folder } }));
        await page.reload();
        await page.getByTestId("fill-workspace").waitFor();

        await gapRow(page, "k0002", "k0001").and(page.locator('[data-active="true"]')).waitFor({ timeout: 15_000 });
        assert.deepEqual(await gapTreeRows(page), [
          ["c001->c002", "0"],
          ["c001->k0001", "1"],
          ["c001->k0002", "2"],
          ["k0002->k0001", "2"],
          ["k0001->c002", "1"],
        ]);
        await page.locator(`[data-testid="chosen-item"][data-path="${grandChosen}"]`).waitFor();

        await gapRow(page, "k0001", "c002").getByTestId("gap-select").click();
        await page.locator(`[data-testid="chosen-item"][data-path="${rightChosen}"]`).waitFor();
        assert.equal(await intentDescription.inputValue(), "right child motion");
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
