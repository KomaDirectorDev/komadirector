// Fill workspace end-to-end tests across Chromium and WebKit:
// default workspace, prompt drafting with prompt.template, manual prompt persistence,
// auto-generated settings form, compare modes, staging keep/discard/accept, ordered chosen
// sequence, run history reuse, batch generation across multiple gaps, evaluation scores, and
// gap classes with engine suggestions and the transition fallback.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { access } from "node:fs/promises";
import { join } from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectSwitch, saveOnFailure, projectWithCuts, settleShownGap, startEnv, unrouteAndWait } from "./harness.ts";

// The step suggestion test must use the deterministic fake even on a developer's machine.
delete process.env.GEMINI_API_KEY;

const gapRow = (page: Page, afterId: string, beforeId: string): Locator =>
  page.locator(`[data-testid=gap-row][data-gap-key="${afterId}->${beforeId}"]`);

for (const name of browserNames) {
  describe(`fill workspace (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `fill workspace (${name})`));
    const requestedWidths = new Set<string>();

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 4);
      browser = await BROWSERS[name]!.launch({ headless: true });
      page = await openUi(browser, env);
      page.on("request", (req) => {
        try {
          const url = new URL(req.url());
          if (url.pathname.startsWith("/img/")) {
            requestedWidths.add(url.searchParams.get("w") ?? "");
          }
        } catch {
          // Ignore non-HTTP requests.
        }
      });
      await page.getByTestId("fill-workspace").waitFor();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("opens directly in Fill with 3 adjacent gaps and thumbnail-tier stage images", async () => {
      await gapRow(page, "c001", "c002").waitFor();
      await gapRow(page, "c002", "c003").waitFor();
      await gapRow(page, "c003", "c004").waitFor();
      assert.equal(await gapRow(page, "c001", "c002").getAttribute("data-active"), "true");
      await page.getByTestId("active-gap-title").filter({ hasText: "img001.png → img002.png" }).waitFor();

      for (const w of requestedWidths) {
        assert.ok(["128", "256", "512"].includes(w), `side-by-side Fill requested unexpected width w=${w}`);
      }
    });

    test("drafts a prompt with prompt.template and persists manual prompt edits", async () => {
      await page.keyboard.press("Alt+a");
      await page.getByTestId("prompt-plugin-select").selectOption("prompt.template");
      const savedPrompt = async () => (await call(env.client.api.GET("/project"))).project.gaps
        .find((x) => x.after === "c001" && x.before === "c002")?.prompt;
      const negative = page.getByTestId("gap-negative-prompt");
      await negative.fill("typed before the draft");
      await page.getByTestId("draft-prompt").click();
      await page.getByTestId("gap-prompt-by").filter({ hasText: "prompt.template@" }).waitFor();
      const drafted = await page.getByTestId("gap-prompt").inputValue();
      assert.ok(drafted.length > 0, "drafted prompt should not be empty");
      await page.getByTestId("prompt-meta").waitFor();
      // The draft's negative prompt replaces the typed one and is saved with the prompt.
      const draftedNegative = await negative.inputValue();
      assert.notEqual(draftedNegative, "typed before the draft");
      assert.ok(draftedNegative.length > 0, "prompt.template drafts a negative prompt");
      assert.equal((await savedPrompt())?.text, drafted);
      assert.equal((await savedPrompt())?.negative, draftedNegative);

      await page.getByTestId("gap-prompt").fill("custom manual bridge between rooftop cuts");
      await page.getByTestId("save-prompt").click();
      await page.getByTestId("gap-prompt-by").filter({ hasText: "manual" }).waitFor();

      await page.reload();
      await page.getByTestId("fill-workspace").waitFor();
      await page.getByTestId("fill-advanced-toggle").click();
      assert.equal(await page.getByTestId("gap-prompt").inputValue(), "custom manual bridge between rooftop cuts");
      assert.equal(await negative.inputValue(), draftedNegative, "saving the prompt alone keeps the negative one");

      const project = (await call(env.client.api.GET("/project"))).project;
      const g = project.gaps.find((x) => x.after === "c001" && x.before === "c002");
      assert.equal(g?.prompt.text, "custom manual bridge between rooftop cuts");
      assert.equal(g?.prompt.by, null);
    });

    test("a draft without a negative prompt keeps the one the gap has", async () => {
      const negative = page.getByTestId("gap-negative-prompt");
      await negative.fill("keep this one");
      const jobs = /\/jobs\/[^/?]+(\?.*)?$/;
      // prompt.template always drafts one: the answer the page reads has it emptied.
      let emptied = 0;
      await page.route(jobs, async (route) => {
        const response = await route.fetch();
        const job = await response.json() as { data?: Record<string, unknown> | null };
        if (job.data && "negative_prompt" in job.data) {
          job.data.negative_prompt = "";
          emptied += 1;
        }
        await route.fulfill({ response, json: job });
      });
      try {
        await page.getByTestId("prompt-plugin-select").selectOption("prompt.template");
        await page.getByTestId("draft-prompt").click();
        await page.getByTestId("gap-prompt-by").filter({ hasText: "prompt.template@" }).waitFor();
        await page.getByTestId("prompt-meta").waitFor();
      } finally {
        await unrouteAndWait(page);
      }
      assert.ok(emptied > 0, "the page read the emptied draft");
      assert.equal(await negative.inputValue(), "keep this one");
      const g = (await call(env.client.api.GET("/project"))).project.gaps.find((x) => x.after === "c001" && x.before === "c002");
      assert.equal(g?.prompt.negative, "keep this one");
      assert.match(g?.prompt.by ?? "", /^prompt\.template@/);
    });

    test("generates candidates, switches compare modes, keeps/discards/accepts multiple ordered chosen images, and reuses run settings", async () => {
      await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      await page.getByTestId("generate-count").fill("4");
      await page.getByTestId("generate-seed").fill("42");

      const spreadInput = page.locator("#plugin-settings-generate_fake-blend_spread");
      await spreadInput.fill("0.45");
      await page.getByTestId("generate-btn").click();

      await page.locator("[data-testid=candidate-item]").nth(3).waitFor({ timeout: 20_000 });
      assert.equal(await page.locator("[data-testid=candidate-item]").count(), 4);

      // Compare modes: flip and onion skin (screen-sized <= 1024, never w=0 original).
      await page.getByTestId("compare-flip").click();
      await page.getByTestId("flip-a").click();
      assert.equal(await page.getByTestId("flip-frame").getAttribute("data-slot"), "a");
      await page.getByTestId("flip-candidate").click();
      assert.equal(await page.getByTestId("flip-frame").getAttribute("data-slot"), "candidate");

      await page.getByTestId("compare-onion").click();
      await page.getByTestId("onion-opacity").fill("75");
      assert.equal(await page.getByTestId("onion-opacity").inputValue(), "75");
      await page.getByTestId("compare-side-by-side").click();
      assert.equal(await requestedWidths.has("0"), false, "original w=0 must never be requested in Fill");

      const c0 = page.locator("[data-testid=candidate-item]").nth(0);
      const c1 = page.locator("[data-testid=candidate-item]").nth(1);
      const c2 = page.locator("[data-testid=candidate-item]").nth(2);
      const p0 = await c0.getAttribute("data-path");
      const p1 = await c1.getAttribute("data-path");
      const p2 = await c2.getAttribute("data-path");
      const c3 = page.locator("[data-testid=candidate-item]").nth(3);
      const p3 = await c3.getAttribute("data-path");
      assert.ok(p0 && p1 && p2 && p3);

      // Star candidate 4, discard candidate 2, accept into ordered chosen sequence.
      await c3.click();
      await page.getByTestId("candidate-keep").click();
      assert.equal(await page.getByTestId("candidate-keep").getAttribute("aria-pressed"), "true");
      await c0.click();
      await page.getByTestId("candidate-accept").click();

      await c1.click();
      await page.getByTestId("candidate-discard").click();
      await page.locator(`[data-testid=candidate-item][data-path="${p1}"]`).waitFor({ state: "detached" });
      assert.equal(await page.locator("[data-testid=candidate-item]").count(), 3);

      await page.locator(`[data-testid=candidate-item][data-path="${p2}"]`).click();
      await page.getByTestId("candidate-accept").click();

      await page.locator("[data-testid=chosen-item]").nth(1).waitFor();
      assert.equal(await page.locator("[data-testid=chosen-item]").nth(0).getAttribute("data-path"), p0);
      assert.equal(await page.locator("[data-testid=chosen-item]").nth(1).getAttribute("data-path"), p2);

      // Reorder chosen sequence: move second earlier -> [p2, p0].
      await page.locator("[data-testid=chosen-item]").nth(1).getByTestId("chosen-move-left").click();
      await page.waitForFunction(
        (expectedFirst) =>
          document.querySelectorAll("[data-testid=chosen-item]")[0]?.getAttribute("data-path") === expectedFirst,
        p2,
      );

      const { folder, project } = await call(env.client.api.GET("/project"));
      const g = project.gaps.find((x) => x.after === "c001" && x.before === "c002");
      assert.deepEqual(g?.chosen, [p2, p0]);
      assert.equal(g?.runs.length, 1);

      // Reuse settings restores seed and spread after changing them.
      await spreadInput.fill("0.2");
      await page.getByTestId("generate-seed").fill("99");
      await page.getByTestId("reuse-run-settings").first().click();
      assert.equal(await spreadInput.inputValue(), "0.45");
      assert.equal(await page.getByTestId("generate-seed").inputValue(), "42");

      const cleanup = page.getByRole("button", { name: "Clean up unchosen candidates" });
      const cancelled = page.waitForEvent("dialog").then(async (dialog) => {
        await dialog.dismiss();
        return dialog.message();
      });
      await cleanup.click();
      assert.match(await cancelled, /Permanently delete 1 file .* across this project/);
      await access(join(folder, p1));

      const confirmed = page.waitForEvent("dialog").then((dialog) => dialog.accept());
      await cleanup.click();
      await confirmed;
      await page.getByRole("status").filter({ hasText: "Removed 1 candidate file." }).waitFor();
      await assert.rejects(access(join(folder, p1)), { code: "ENOENT" });
      await Promise.all([p0, p2, p3].map((path) => access(join(folder, path))));
      assert.equal(await page.getByTestId("candidate-item").count(), 3);
      assert.equal(await page.getByTestId("chosen-item").count(), 2);
    });

    test("batch generates across multiple selected gaps with live per-gap status", async () => {
      await gapRow(page, "c002", "c003").getByTestId("gap-batch-check").check();
      await gapRow(page, "c003", "c004").getByTestId("gap-batch-check").check();
      await page.getByTestId("batch-generate-btn").filter({ hasText: "Generate 2 selected gaps" }).waitFor();

      await page.getByTestId("generate-count").fill("2");
      await page.getByTestId("generate-seed").fill("");
      await page.getByTestId("batch-generate-btn").click();

      await gapRow(page, "c002", "c003").getByTestId("gap-status").filter({ hasText: "2 cand" }).waitFor({ timeout: 20_000 });
      await gapRow(page, "c003", "c004").getByTestId("gap-status").filter({ hasText: "2 cand" }).waitFor({ timeout: 20_000 });

      const project = (await call(env.client.api.GET("/project"))).project;
      assert.equal(project.gaps.find((x) => x.after === "c002" && x.before === "c003")?.runs[0]?.outputs.length, 2);
      assert.equal(project.gaps.find((x) => x.after === "c003" && x.before === "c004")?.runs[0]?.outputs.length, 2);
    });

    test("classifies the gap, lets the author change the class, suggests an engine and offers a transition", async () => {
      await gapRow(page, "c003", "c004").getByTestId("gap-select").click();
      const badge = gapRow(page, "c003", "c004").getByTestId("gap-class-badge");
      await badge.waitFor({ timeout: 20_000 });
      const computed = await page.getByTestId("gap-class-select").inputValue();
      assert.ok(["same-shot", "cut", "large-motion"].includes(computed), computed);
      await page.getByTestId("gap-class-by").filter({ hasText: "computed · prompt." }).waitFor();

      await page.getByTestId("gap-class-select").selectOption("cut");
      await page.getByTestId("gap-class-by").filter({ hasText: "set by you" }).waitFor();
      assert.equal(await badge.getAttribute("data-gap-class"), "cut");
      await page.getByTestId("gap-transition-hint").waitFor();
      // generate.fake-blend declares `route_cut`: suggested, and already the engine in use
      await page.getByTestId("suggested-engine").filter({ hasText: "generate.fake-blend · in use" }).waitFor();

      await page.getByTestId("gap-class-select").selectOption("same-shot");
      await page.getByTestId("suggested-engine").filter({ hasText: "motion.fake-crossfade (a clip)" }).waitFor();
      await page.getByTestId("use-suggested-engine").click();
      await page.getByTestId("generate-btn").filter({ hasText: "Generate clip" }).waitFor();
      await page.getByTestId("generate-btn").click();
      // the clip is listed by the clip panel, not among the still candidates
      await page.getByTestId("clip-item").first().waitFor({ timeout: 20_000 });
      await gapRow(page, "c003", "c004").getByTestId("gap-status").filter({ hasText: "2 cand" }).waitFor(); // 2 stills from the batch
      let gap = (await call(env.client.api.GET("/project"))).project.gaps.find((g) => g.after === "c003" && g.before === "c004");
      const clipRun = gap?.runs.find((run) => run.plugin.startsWith("motion.fake-crossfade@"));
      const runId = clipRun?.outputs[0]?.split("/")[1];
      assert.ok(runId, JSON.stringify(gap?.runs));
      const record = await call(env.client.api.GET("/runs/{run_id}", { params: { path: { run_id: runId } } }));
      assert.equal(record.route?.gapClass?.value, "same-shot");
      assert.equal(record.route?.gapClass?.by, null);
      assert.equal(record.route?.suggested, "motion.fake-crossfade");
      assert.equal(record.route?.followed, true);
      // a clip is never offered for Accept: the core refuses to choose or key it; it can fill the gap
      assert.equal(await page.locator(`[data-testid="candidate-item"][data-path="${clipRun?.outputs[0]}"]`).count(), 0);
      await page.getByTestId("use-clip-btn").first().waitFor();

      await page.getByTestId("gap-transition-select").selectOption("fade");
      await page.getByTestId("gap-transition-note").waitFor();
      await gapRow(page, "c003", "c004").getByTestId("gap-status").filter({ hasText: "fade" }).waitFor();
      gap = (await call(env.client.api.GET("/project"))).project.gaps.find((g) => g.after === "c003" && g.before === "c004");
      assert.equal(gap?.transition, "fade");
      await page.getByTestId("gap-transition-select").selectOption("");
      await page.getByTestId("gap-transition-note").waitFor({ state: "detached" });

      // Auto: the author's class is cleared and the prompt plugin's class comes back
      await page.getByTestId("gap-class-select").selectOption("");
      await page.getByTestId("gap-class-by").filter({ hasText: "computed · prompt." }).waitFor({ timeout: 20_000 });
      assert.equal(await page.getByTestId("gap-class-select").inputValue(), computed);
    });

    test("evaluates candidates with the fake evaluator and shows scores and comments on them (FR-13)", async () => {
      await gapRow(page, "c002", "c003").getByTestId("gap-select").click();
      await page.getByTestId("active-gap-title").filter({ hasText: "img002.png → img003.png" }).waitFor();
      const items = page.locator("[data-testid=candidate-item]");
      await items.nth(1).waitFor();
      assert.equal(await page.getByTestId("candidate-score").count(), 0);
      assert.equal(await page.getByTestId("candidate-sort").count(), 0, "no sort control before any evaluation");

      await page.getByTestId("evaluate-plugin-select").selectOption("evaluate.fake-similarity");
      await page.getByTestId("evaluate-btn").filter({ hasText: "Evaluate 2 candidates" }).click();

      // A score badge per candidate, from the core's run records.
      await page.getByTestId("candidate-score").nth(1).waitFor({ timeout: 20_000 });
      const evaluations = (
        await call(env.client.api.GET("/gaps/{after}/{before}/evaluations", { params: { path: { after: "c002", before: "c003" } } }))
      ).evaluations;
      assert.equal(evaluations.length, 2);
      const scoreOf = new Map(evaluations.map((e) => [e.candidate, e.score]));
      for (let i = 0; i < 2; i++) {
        const path = await items.nth(i).getAttribute("data-path");
        const shown = await items.nth(i).getByTestId("candidate-score").textContent();
        assert.equal(shown, scoreOf.get(path!)!.toFixed(2));
      }
      await page.getByTestId("evaluate-btn").filter({ hasText: "Re-evaluate 2 candidates" }).waitFor();

      // The focused candidate's plugin, score and comment.
      await items.nth(0).click();
      const verdict = page.getByTestId("candidate-verdict");
      await verdict.waitFor();
      assert.equal(await verdict.getAttribute("data-plugin"), evaluations[0]!.plugin);
      const comment = await verdict.getByTestId("verdict-comment").textContent();
      assert.ok(comment === "fits between the two cuts" || comment === "drifts away from both cuts", comment ?? "");

      // Best score first.
      await page.getByTestId("candidate-sort").selectOption("score");
      const top = Math.max(...evaluations.map((e) => e.score!));
      const best = evaluations.filter((e) => e.score === top).map((e) => e.candidate);
      await page.waitForFunction(
        (paths) => paths.includes(document.querySelector("[data-testid=candidate-item]")?.getAttribute("data-path") ?? ""),
        best,
      );

      // Evaluations are not candidates: the gap still has only its generation run.
      const project = (await call(env.client.api.GET("/project"))).project;
      assert.equal(project.gaps.find((x) => x.after === "c002" && x.before === "c003")?.runs.length, 1);
    });

    test("keeps gap drafts across workspaces and clears them when the project changes", async () => {
      // Before the trip to Arrange: coming back to an unclassified gap would classify it again, and Close
      // would ask about that job instead of closing.
      await settleShownGap(env, page);
      const negative = page.getByTestId("gap-negative-prompt");
      await negative.fill("Draft for this project");
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-advanced-toggle").click();
      assert.equal(await negative.inputValue(), "Draft for this project");
      assert.equal(await gapRow(page, "c002", "c003").getByTestId("gap-batch-check").isChecked(), true);

      await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
      await page.getByTestId("no-project").waitFor();
      await projectWithCuts(env, 4);
      // If the UI saw the new project before its import, with only the blank cut, it opened in Arrange
      //: wait for either, then go back to Fill.
      await page.locator("[data-testid=workspace-arrange][aria-pressed=true], [data-testid=gap-row]").first().waitFor();
      await page.getByTestId("workspace-fill").click();
      await gapRow(page, "c002", "c003").waitFor();
      await page.getByTestId("fill-advanced-toggle").click();
      assert.equal(await negative.inputValue(), "");
      assert.equal(await gapRow(page, "c002", "c003").getByTestId("gap-batch-check").isChecked(), false);
    });

    test("writes intent, reviews suggested steps, generates and accepts without Advanced", async () => {
      // Wait for the previous test's switch to Fill to be remembered before reloading, otherwise
      // useResumeView can restore the earlier Arrange view after GET /settings resolves.
      const folder = (await call(env.client.api.GET("/project"))).folder;
      const deadline = Date.now() + 10_000;
      for (;;) {
        const views = (await call(env.client.api.GET("/settings"))).values["ui.projectViews"] as
          | Record<string, { workspace?: string }>
          | undefined;
        if (views?.[folder]?.workspace === "fill") break;
        if (Date.now() > deadline) assert.fail(`Fill workspace was not remembered: ${JSON.stringify(views?.[folder])}`);
        await new Promise((r) => setTimeout(r, 50));
      }
      await page.reload();
      await page.getByTestId("intent-card").waitFor();
      assert.equal(await page.getByTestId("fill-advanced-settings").isVisible(), false);
      assert.equal(await page.getByTestId("gap-runs").isVisible(), false);
      await page.getByLabel("Description").fill("Mira turns toward the door. She reaches for the handle.");
      await page.getByLabel("Camera", { exact: true }).fill("Hold the wide shot");
      await page.getByLabel("Keep", { exact: true }).fill("Warm hallway light");
      await page.getByLabel("Avoid", { exact: true }).fill("Camera shake");
      await page.getByRole("button", { name: "Suggest steps" }).click();
      await page.getByLabel(/Suggested step 1/).fill("Mira turns and pauses");
      await page.getByRole("button", { name: "Add suggestion" }).first().click();
      await page.getByRole("button", { name: "Dismiss" }).click();
      assert.equal(await page.getByLabel("Step 1", { exact: true }).inputValue(), "Mira turns and pauses");

      await page.getByTestId("generate-btn").click();
      await page.getByTestId("candidate-item").nth(1).waitFor({ timeout: 20_000 });
      await page.getByTestId("candidate-item").first().click();
      await page.getByTestId("candidate-accept").click();
      await page.getByTestId("chosen-item").first().waitFor();
      await page.getByLabel("Key frame").fill("18");
      await page.getByRole("button", { name: "Make key" }).click();
      await page.getByTestId("middle-stage-label").filter({ hasText: "Key k0001" }).waitFor();
      await page.getByTestId("candidate-item").nth(1).click();
      await page.getByTestId("candidate-accept").click();
      await page.getByTestId("chosen-item").nth(1).waitFor();
      assert.equal(await page.getByRole("button", { name: "Make key", exact: true }).count(), 0);
      await page.getByLabel("Key for step 1").selectOption("k0001");
      const [saved] = await Promise.all([
        page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/intent")),
        page.getByRole("button", { name: "Save intent" }).click(),
      ]);
      assert.ok(saved.ok());
      await page.reload();
      await page.getByLabel("Key for step 1").waitFor();
      assert.equal(await page.getByLabel("Key for step 1").inputValue(), "k0001");
      assert.equal(await page.getByLabel("Time for step 1", { exact: true }).textContent(), "Frame 18");

      const project = (await call(env.client.api.GET("/project"))).project;
      const gap = project.gaps.find((g) => g.after === "c001" && g.before === "c002");
      assert.deepEqual(gap?.intentKeyIds, ["k0001"]);
      assert.deepEqual(gap?.intent?.avoid, ["Camera shake"]);
      const runId = gap?.runs[0]?.outputs[0]?.split("/")[1];
      assert.ok(runId);
      const run = await call(env.client.api.GET("/runs/{run_id}", { params: { path: { run_id: runId } } }));
      assert.deepEqual(run.input.intent, gap?.intent);
      assert.equal(await page.getByTestId("fill-advanced-toggle").getAttribute("aria-pressed"), "false");

      if (name === "chromium" && process.env.KOMADIRECTOR_FILL_SCREENSHOT) {
        await page.screenshot({ path: process.env.KOMADIRECTOR_FILL_SCREENSHOT });
      }
    });

  });
}
