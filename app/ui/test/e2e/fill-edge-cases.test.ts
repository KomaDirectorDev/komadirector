// Issue #28 edge cases in Fill: key offsets, Move responses, Intent saves, and step suggestions.
// Every asynchronous order is forced with held routes and `fetchRoute`; no timing delays.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { rm } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { seedFlipbook } from "../../../test/flipbook-fixture.ts";
import {
  BROWSERS, type Env, browserNames, cutOrder, fetchRoute, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait,
} from "./harness.ts";

const LIMIT = { timeout: 90_000 };

// Suggested steps must come from the deterministic fake even on a developer's machine.
delete process.env.GEMINI_API_KEY;

for (const name of browserNames) {
  describe(`Fill key-offset, intent and suggestion edge cases (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 5);
      browser = await BROWSERS[name]!.launch({ headless: true });
      page = await openUi(browser, env);
      page.setDefaultTimeout(15_000);
      await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
    });
    afterEach(saveOnFailure(() => page, `fill-edge-cases (${name})`));
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const newProject = async (cuts: number) => {
      await rm(path.join(env.work, "images"), { recursive: true, force: true });
      await projectWithCuts(env, cuts);
      const { folder } = await call(env.client.api.GET("/project"));
      await page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor();
    };
    const openKeyProject = async () => {
      await newProject(5);
      const { keys: [k1, k2, k3] } = await seedFlipbook(env.client);
      assert.ok(k1 && k2 && k3);
      const { folder } = await call(env.client.api.GET("/project"));
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      await page.locator(`[data-testid=key-marker][data-key="${k3}"]`).waitFor();
      return { k1, k2, k3 };
    };
    const marker = (id: string) => page.locator(`[data-testid=key-marker][data-key="${id}"]`);
    const offsetInput = () => page.getByTestId("key-offset-input");
    const moveBtn = () => page.getByTestId("key-offset-apply");
    const offsetConflict = (id: string) => page.locator(`[data-testid=saved-offset-changed][data-key="${id}"]`);
    const intentField = (label: string) => label === "Description"
      ? page.getByTestId("intent-card").locator("textarea").first()
      : page.getByTestId("intent-card").getByLabel(label, { exact: true });
    const saveIntentBtn = () => page.getByRole("button", { name: "Save intent" });
    const pressSaveIntent = async () => {
      await Promise.all([
        page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/intent") && response.ok()),
        saveIntentBtn().click(),
      ]);
      await page.locator("[data-testid=intent-card] button:disabled").filter({ hasText: "Save intent" }).waitFor();
    };
    const dropped = () => page.getByTestId("dropped-inputs");

    test("typing through the new saved offset hides the banner but keeps the conflict, and mid-typing is never overwritten", LIMIT, async () => {
      const { k1 } = await openKeyProject();
      await marker(k1).focus();
      await offsetInput().fill("5");
      // External move to 6 opens the conflict banner.
      await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k1 } }, body: { timeFrames: 6 } }));
      await offsetConflict(k1).filter({ hasText: "(now 6)" }).waitFor();
      assert.equal(await moveBtn().isDisabled(), true);

      // Retyping "64": passing through "6" hides the banner, then "64" shows it again with Move still disabled.
      await offsetInput().fill("6");
      await offsetConflict(k1).waitFor({ state: "detached" });
      assert.equal(await moveBtn().isDisabled(), true);
      await offsetInput().fill("64");
      await offsetConflict(k1).filter({ hasText: "Yours (64)" }).waitFor();
      assert.equal(await moveBtn().isDisabled(), true);

      // Choosing "Take the saved one" resets to 6; then test mid-typing when saved becomes 4 while "4" is in the box.
      await offsetConflict(k1).getByRole("button", { name: "Take the saved one" }).click();
      await offsetConflict(k1).waitFor({ state: "detached" });
      assert.equal(await offsetInput().inputValue(), "6");

      await offsetInput().fill("4");
      await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k1 } }, body: { timeFrames: 4 } }));
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="4"]`).waitFor();
      assert.equal(await offsetConflict(k1).count(), 0, "banner hidden while equal to saved");

      // Another external move to 5 must NOT overwrite the user's typed "4".
      await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k1 } }, body: { timeFrames: 5 } }));
      await offsetConflict(k1).filter({ hasText: "(now 5). Yours (4)" }).waitFor();
      assert.equal(await offsetInput().inputValue(), "4");
    });

    test("nudging and dragging work when conflict is hidden (A1), clear stale typed offset after typing back (A2), and marker advertises conflict disablement (B2) + drag guards (B3)", LIMIT, async () => {
      const { k1, k2 } = await openKeyProject();
      const dragToLeft = async (id: string) => {
        const box = (await marker(id).boundingBox())!;
        const strip = (await page.getByTestId("key-strip").boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.down();
        await page.mouse.move(Math.max(1, strip.x - 8), box.y + box.height / 2, { steps: 4 });
      };

      // Open a conflict on k1 (saved 3, typed 5, external move to 4): B2 attributes + drag guard (B3).
      await marker(k1).focus();
      await offsetInput().fill("5");
      await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k1 } }, body: { timeFrames: 4 } }));
      await offsetConflict(k1).filter({ hasText: "(now 4)" }).waitFor();
      assert.equal(await marker(k1).getAttribute("aria-disabled"), "true");
      assert.match((await marker(k1).getAttribute("aria-valuetext")) ?? "", /choose which offset to keep first/);
      assert.match((await marker(k1).getAttribute("title")) ?? "", /choose which offset to keep first/);

      // Dragging while conflict is open does nothing (does not enter .dragging or move the key).
      await dragToLeft(k1);
      assert.equal(await page.locator(`[data-testid=key-marker][data-key="${k1}"].dragging`).count(), 0);
      await page.mouse.up();
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="4"]`).waitFor();
      assert.equal(await offsetConflict(k1).count(), 1);
      assert.equal(await offsetInput().inputValue(), "5");

      // A1: when the external offset matches what was typed (5), the banner hides, aria-disabled clears, and nudge works.
      await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k1 } }, body: { timeFrames: 5 } }));
      await offsetConflict(k1).waitFor({ state: "detached" });
      assert.equal(await marker(k1).getAttribute("aria-disabled"), null);
      assert.doesNotMatch((await marker(k1).getAttribute("aria-valuetext")) ?? "", /choose which offset to keep first/);
      await marker(k1).focus();
      const nudgeA1 = page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith(`/keys/${k1}/time`) && response.ok());
      await marker(k1).press("ArrowLeft");
      await nudgeA1;
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="4"]:not(.typed)`).waitFor();
      await page.waitForFunction(() => (document.querySelector("[data-testid=key-offset-input]") as HTMLInputElement | null)?.value === "4");
      assert.equal(await offsetInput().inputValue(), "4");

      // A2: type 5, type back to saved 4, then nudge right to 5 -> field shows 5, not .typed, and leaving does not stop.
      await offsetInput().fill("5");
      // With another offset typed, Move is enabled once the page has finished the nudge above; until then arrow keys do nothing.
      await page.locator("[data-testid=key-offset-apply]:enabled").waitFor();
      await offsetInput().fill("4");
      await marker(k1).focus();
      const nudgeA2 = page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith(`/keys/${k1}/time`) && response.ok());
      await marker(k1).press("ArrowRight");
      await nudgeA2;
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="5"]:not(.typed)`).waitFor();
      await page.waitForFunction(() => (document.querySelector("[data-testid=key-offset-input]") as HTMLInputElement | null)?.value === "5");
      assert.equal(await offsetInput().inputValue(), "5");
      await page.getByTestId("workspace-timeline").click();
      await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor();
      assert.equal(await page.getByTestId("save-notice").count(), 0);
      await page.getByTestId("workspace-fill").click();
      await marker(k2).waitFor();

      // B3: dragging a key with a typed offset moves the key without replacing the typed text.
      await marker(k2).focus();
      await offsetInput().fill("5");
      // The page has finished the nudge of k1; until then a drag does not start.
      await page.locator("[data-testid=key-offset-apply]:enabled").waitFor();
      await dragToLeft(k2);
      await page.locator(`[data-testid=key-marker][data-key="${k2}"][aria-valuenow="1"].dragging`).waitFor();
      await page.mouse.up();
      // Move is enabled again once the page has handled the answer to the drag, also a refusal. Only then does the marker
      // show the saved offset: while the answer is missing it shows the target.
      await page.locator("[data-testid=key-offset-apply]:enabled").waitFor();
      await page.locator(`[data-testid=key-marker][data-key="${k2}"][aria-valuenow="1"]`).waitFor();
      assert.equal(await offsetInput().inputValue(), "5", "dragging must not replace typed text");
    });

    test("gap disappearing in Move response neither flashes old frame nor reports a key-only drop (B3)", LIMIT, async () => {
      const { k1, k2 } = await openKeyProject();
      // Type an offset on k2 so we can verify it is reported only as gap-gone, never as key-gone.
      await marker(k2).focus();
      await offsetInput().fill("5");
      await marker(k1).focus();

      // Watch every data-frame attribute mutation on the key strip.
      const recorder = await page.getByTestId("key-strip").evaluateHandle((strip) => {
        const taken: Record<string, number[]> = {};
        const take = (records: MutationRecord[]) => {
          const markers = new Set(records.map((record) => record.target as Element));
          for (const m of markers) {
            const before = records.filter((record) => record.target === m).slice(1).map((record) => Number(record.oldValue));
            (taken[m.getAttribute("data-key")!] ??= []).push(...before, Number(m.getAttribute("data-frame")));
          }
        };
        const observer = new MutationObserver(take);
        observer.observe(strip, { subtree: true, attributes: true, attributeFilter: ["data-frame"], attributeOldValue: true });
        return { stop: () => { take(observer.takeRecords()); observer.disconnect(); return taken; } };
      });

      let dropGap = true;
      await page.route("**/project", async (route) => {
        if (!dropGap || route.request().method() !== "GET") return route.continue();
        const response = await fetchRoute(route);
        const body = await response.json() as { project: { cuts: { id: string }[] } };
        body.project.cuts = body.project.cuts.slice(1);
        await route.fulfill({ response, json: body });
      });
      await page.route(`**/keys/${k1}/time`, async (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        const response = await fetchRoute(route);
        const body = await response.json() as { project: { cuts: { id: string }[] } };
        body.project.cuts = body.project.cuts.slice(1);
        await route.fulfill({ response, json: body });
      });
      try {
        await marker(k1).press("ArrowRight"); // 3 -> 4
        await page.getByTestId("key-strip-section").waitFor({ state: "detached" });
      } finally {
        dropGap = false;
        await unrouteAndWait(page);
      }
      const frames = await recorder.evaluate((it) => it.stop());
      assert.deepEqual(frames[k1] ?? [], [4], "k1 must never jump back to old frame 3 before disappearing");
      await dropped().filter({ hasText: `the offset of key ${k2} 5` }).waitFor();
      assert.doesNotMatch(await dropped().innerText(), /A key of the gap/, "reported as gap-gone, not key-gone");
    });

    test("Generate keeps an empty step row in focus while Save intent removes it (C1)", LIMIT, async () => {
      await newProject(3);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);

      // Add an empty step row, hold settings validation during Generate, focus the empty row, and release.
      await page.getByRole("button", { name: "Add step" }).click();
      const step1 = page.getByLabel("Step 1", { exact: true });
      await step1.waitFor();

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/settings/validate", async (route) => {
        await gate;
        await route.continue();
      });
      try {
        const asked = page.waitForRequest("**/settings/validate");
        const saved = page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/intent") && response.ok());
        // Generate submits POST /jobs only after `saveIntent` (and its flushSync) has finished.
        const submitted = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname === "/jobs");
        await page.getByTestId("generate-btn").click();
        await asked;
        await step1.focus();
        release();
        await Promise.all([saved, submitted]);
      } finally {
        await unrouteAndWait(page, release);
      }
      // The empty step row stayed on screen and kept focus so typing goes into it.
      await page.keyboard.type("turns");
      assert.equal(await step1.inputValue(), "turns");

      // Adding another empty row and clicking Save intent removes the empty row while keeping "turns".
      await page.getByRole("button", { name: "Add step" }).click();
      const step2 = page.getByLabel("Step 2", { exact: true });
      await step2.waitFor();
      await pressSaveIntent();
      await step2.waitFor({ state: "detached" });
      assert.equal(await step1.inputValue(), "turns");
    });

    test("unedited suggestions are named when a cut is deleted with an unsaved intent field (B1) and on FillInspector unmount (B3)", LIMIT, async () => {
      // B1: 4 cuts, suggest two steps, add the first (creating unsaved Intent steps), delete cut b -> both named.
      await newProject(4);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const [a, b] = (await cutOrder(env)) as [string, string, string, string];
      await intentField("Description").fill("she turns. she smiles");
      await pressSaveIntent();
      await page.getByRole("button", { name: "Suggest steps" }).click();
      await page.getByLabel(/^Suggested step 2/).waitFor();
      await page.getByRole("button", { name: "Add suggestion" }).first().click();
      await call(env.client.api.POST("/cuts/delete", { body: { ids: [b] } }));
      const lineB1 = dropped().filter({ hasText: `The cuts changed and the gap ${a}→${b} is gone.` });
      await lineB1.filter({ hasText: "the intent she turns" }).filter({ hasText: "a suggested step she smiles" }).waitFor();

      // B3: 2 cuts -> save description, suggest steps (unedited), delete cut b so 1 cut remains (FillInspector unmounts).
      await newProject(2);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const [c1, c2] = (await cutOrder(env)) as [string, string];
      await intentField("Description").fill("she turns. she smiles");
      await pressSaveIntent();
      await page.getByRole("button", { name: "Suggest steps" }).click();
      await page.getByLabel(/^Suggested step 2/).waitFor();
      await call(env.client.api.POST("/cuts/delete", { body: { ids: [c2] } }));
      await page.getByTestId("fill-empty").waitFor();
      const lineB3 = dropped().filter({ hasText: `The cuts changed and the gap ${c1}→${c2} is gone.` });
      await lineB3.filter({ hasText: "a suggested step she turns" }).filter({ hasText: "a suggested step she smiles" }).waitFor();
    });

    test("nudging cannot dismiss a conflict question or replace typed text", LIMIT, async () => {
      const { k1 } = await openKeyProject();
      await marker(k1).focus();
      await offsetInput().fill("5");
      await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k1 } }, body: { timeFrames: 4 } }));
      await offsetConflict(k1).filter({ hasText: "(now 4)" }).waitFor();

      // Nudging while the conflict is open is ignored: key stays at 4, conflict stays open, "5" stays.
      await marker(k1).focus();
      await marker(k1).press("ArrowLeft");
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="4"]`).waitFor();
      assert.equal(await offsetConflict(k1).count(), 1);
      assert.equal(await offsetInput().inputValue(), "5");

      // After taking the saved one (4), typing "5" and nudging left to 3 keeps "5" in the input.
      await offsetConflict(k1).getByRole("button", { name: "Take the saved one" }).click();
      await offsetConflict(k1).waitFor({ state: "detached" });
      await offsetInput().fill("5");
      await marker(k1).focus();
      await marker(k1).press("ArrowLeft");
      // Move is enabled again once the page has handled the answer to the nudge, also a refusal. Only then does the marker
      // show the saved offset: while the answer is missing it shows the target.
      await page.locator("[data-testid=key-offset-apply]:enabled").waitFor();
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="3"]`).waitFor();
      assert.equal(await offsetInput().inputValue(), "5", "nudging never replaces typed text");
    });

    test("lost Move response with continued typing preserves text without a conflict question", LIMIT, async () => {
      const { k1 } = await openKeyProject();
      await marker(k1).focus();
      await offsetInput().fill("5");

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route(`**/keys/${k1}/time`, async (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        await fetchRoute(route); // core saves 5
        await gate;
        await route.abort("failed"); // response lost
      });
      try {
        const asked = page.waitForRequest(`**/keys/${k1}/time`);
        const refreshed = page.waitForResponse(async (response) => {
          if (response.request().method() !== "GET" || new URL(response.url()).pathname !== "/project" || !response.ok()) return false;
          const body = await response.json().catch(() => null) as { project?: { keys?: { id: string; timeFrames: number }[] } } | null;
          return body?.project?.keys?.some((k) => k.id === k1 && k.timeFrames === 5) === true;
        });
        await moveBtn().click();
        await asked;
        await offsetInput().fill("7");
        await refreshed; // event arrived with saved = 5 before abort
        release();
        await page.getByTestId("key-time-error").waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
      // Lost Move test: also wait for the marker to draw the new offset 5 before checking no conflict.
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="5"]`).waitFor();
      assert.equal(await offsetInput().inputValue(), "7");
      assert.equal(await offsetConflict(k1).count(), 0, "no conflict question for the user's own Move");
    });

    test("successful Move response missing the key does not report the moved value as not applied", LIMIT, async () => {
      const { k1 } = await openKeyProject();
      await marker(k1).focus();
      await offsetInput().fill("5");

      let hideKey = true;
      await page.route("**/project", async (route) => {
        if (!hideKey || route.request().method() !== "GET") return route.continue();
        const response = await fetchRoute(route);
        const body = await response.json() as { project: { keys: { id: string }[] } };
        body.project.keys = body.project.keys.filter((item) => item.id !== k1);
        await route.fulfill({ response, json: body });
      });
      await page.route(`**/keys/${k1}/time`, async (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        const response = await fetchRoute(route);
        const body = await response.json() as { project: { keys: { id: string }[] } };
        body.project.keys = body.project.keys.filter((item) => item.id !== k1);
        await route.fulfill({ response, json: body });
      });
      try {
        await moveBtn().click();
        await marker(k1).waitFor({ state: "detached" });
      } finally {
        hideKey = false;
        await unrouteAndWait(page);
      }
      assert.equal(await dropped().count(), 0, "applied Move must not be reported as dropped");
    });

    test("refused Move followed by retyping the previous value asks no question when another actor moves to the refused offset", LIMIT, async () => {
      const { k1 } = await openKeyProject();
      await marker(k1).focus();
      await offsetInput().fill("5");

      let refuse = true;
      await page.route(`**/keys/${k1}/time`, async (route) => {
        if (refuse && route.request().method() === "PUT") {
          refuse = false;
          await route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ error: { type: "InvalidKeyTime", message: "refused" } }) });
          return;
        }
        await route.continue();
      });
      try {
        await moveBtn().click();
        await page.getByTestId("key-time-error").filter({ hasText: "refused" }).waitFor();
      } finally {
        await unrouteAndWait(page);
      }

      // User retypes previous saved offset 3, then another actor moves the key to 5.
      await offsetInput().fill("3");
      await call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: k1 } }, body: { timeFrames: 5 } }));
      await page.locator(`[data-testid=key-marker][data-key="${k1}"][aria-valuenow="5"]`).waitFor();
      assert.equal(await offsetInput().inputValue(), "5");
      assert.equal(await offsetConflict(k1).count(), 0, "no unnecessary conflict after refused Move");
    });

    test("switching away and back during a Move keeps the target position until the response arrives", LIMIT, async () => {
      const { k2 } = await openKeyProject();
      const cuts = await cutOrder(env);
      const firstGap = `${cuts[0]}->${cuts[1]}`;
      const secondGap = `${cuts[1]}->${cuts[2]}`;

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route(`**/keys/${k2}/time`, async (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        await gate;
        await route.continue();
      });
      try {
        await marker(k2).focus();
        const asked = page.waitForRequest(`**/keys/${k2}/time`);
        await marker(k2).press("ArrowRight"); // 3 -> 4 (frame 6 -> 7)
        await asked;
        await page.locator(`[data-testid=key-marker][data-key="${k2}"][aria-valuenow="4"]`).waitFor();

        // Switch to another gap and back while the Move is still held.
        await page.locator(`[data-testid=gap-row][data-gap-key="${secondGap}"] [data-testid=gap-select]`).click();
        await page.locator(`[data-testid=gap-row][data-gap-key="${secondGap}"][data-active=true]`).waitFor();
        await page.locator(`[data-testid=gap-row][data-gap-key="${firstGap}"] [data-testid=gap-select]`).click();
        await page.locator(`[data-testid=gap-row][data-gap-key="${firstGap}"][data-active=true]`).waitFor();

        // Target position stays shown on remount (no jump back to 3 / frame 6).
        await page.locator(`[data-testid=key-marker][data-key="${k2}"][aria-valuenow="4"][data-frame="7"]`).waitFor();
        release();
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.locator(`[data-testid=key-marker][data-key="${k2}"][aria-valuenow="4"][data-frame="7"]`).waitFor();
    });

    test("delayed Intent save response does not raise a conflict when the user typed on a newer saved value, and empty step rows clear after save", LIMIT, async () => {
      await newProject(3);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const [a, b] = (await cutOrder(env)) as [string, string, string];

      // Empty step row disappears after Save intent.
      await page.getByRole("button", { name: "Add step" }).click();
      await page.getByLabel("Step 1", { exact: true }).waitFor();
      await pressSaveIntent();
      await page.getByLabel("Step 1", { exact: true }).waitFor({ state: "detached" });

      // Delayed Intent save response after event + external edit + typing on top of visible value.
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/intent", async (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        const response = await fetchRoute(route);
        await gate;
        await route.fulfill({ response });
      });
      try {
        await intentField("Description").fill("rain");
        const asked = page.waitForRequest("**/gaps/*/*/intent");
        // Wait until React actually applies the GET /project containing "rain" and clears the pending edit,
        // not merely until any GET /project response reaches the browser.
        const appliedOwn = page.waitForEvent("console", {
          predicate: (message) => message.text().includes("a saved intent changed or its changes are over"),
        });
        await saveIntentBtn().click();
        await asked;
        await appliedOwn;

        // Another actor saves "they leave" before the HTTP response to "rain" returns.
        await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
          params: { path: { after: a, before: b } }, body: { intent: { description: "they leave" }, keyIds: [] },
        }));
        await page.waitForFunction(() => (document.querySelector("[data-testid=intent-card] textarea") as HTMLTextAreaElement | null)?.value === "they leave");

        // User types on top of "they leave", then the delayed response for "rain" arrives.
        await intentField("Description").fill("they leave now");
        release();
        await page.locator("[data-testid=intent-card] button:enabled").filter({ hasText: "Save intent" }).waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
      assert.equal(await intentField("Description").inputValue(), "they leave now");
      assert.equal(await page.getByTestId("saved-intent-changed").count(), 0, "no conflict for the visible value the user typed over");

      // Forced opposite order (the CI race): the other actor saves before the page reads "storm" from GET /project.
      // While the save response is held, "storm" stays; once the response arrives, the newer saved value shows with no conflict.
      await pressSaveIntent();
      let releasePut!: () => void;
      let releaseGet!: () => void;
      const putGate = new Promise<void>((resolve) => (releasePut = resolve));
      const getGate = new Promise<void>((resolve) => (releaseGet = resolve));
      let savedOnCore!: () => void;
      const coreHasOwn = new Promise<void>((resolve) => (savedOnCore = resolve));
      await page.route("**/gaps/*/*/intent", async (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        const response = await fetchRoute(route);
        savedOnCore();
        await putGate;
        await route.fulfill({ response });
      });
      await page.route("**/project", async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        await getGate;
        await route.continue();
      });
      try {
        await intentField("Description").fill("storm");
        await saveIntentBtn().click();
        await coreHasOwn;
        // Another actor overwrites before any GET /project returns "storm", and fills in Keep, which the user did not change.
        await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
          params: { path: { after: a, before: b } }, body: { intent: { description: "clear sky", keep: ["hat"] }, keyIds: [] },
        }));
        releaseGet();
        // "hat" on screen: the page holds the other actor's save, and its own is still unanswered.
        await page.waitForFunction(() => [...document.querySelectorAll("[data-testid=intent-card] textarea")].some((field) => (field as HTMLTextAreaElement).value === "hat"));
        assert.equal(await intentField("Description").inputValue(), "storm", "the user's text stays until its save is answered");
        assert.equal(await page.getByTestId("saved-intent-changed").count(), 0, "no question while the save is unanswered");
        // Release the delayed PUT response; the page adopts "clear sky" cleanly with no conflict banner.
        releasePut();
        await page.waitForFunction(() => (document.querySelector("[data-testid=intent-card] textarea") as HTMLTextAreaElement | null)?.value === "clear sky");
      } finally {
        await unrouteAndWait(page, () => {
          releaseGet();
          releasePut();
        });
      }
      assert.equal(await page.getByTestId("saved-intent-changed").count(), 0);
      assert.equal(await saveIntentBtn().isDisabled(), true);
    });

    test("unedited suggestions are named when a cut is deleted, reverted suggestion clears edited flag, and discarded response shows notice", LIMIT, async () => {
      await newProject(4);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const [a, b] = (await cutOrder(env)) as [string, string, string, string];
      const suggestBtn = page.getByRole("button", { name: "Suggest steps" });
      const first = page.getByLabel(/^Suggested step 1/);
      const descChanged = page.getByTestId("saved-description-changed");

      // 1. Stale edited flag: edit suggestion 1, external change opens conflict, revert to original, external reverts description.
      await intentField("Description").fill("she turns. she smiles");
      await pressSaveIntent();
      await suggestBtn.click();
      await first.waitFor();
      const orig = await first.inputValue();
      await first.fill("she pauses");
      await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
        params: { path: { after: a, before: b } }, body: { intent: { description: "they leave" }, keyIds: [] },
      }));
      await descChanged.waitFor();
      await first.fill(orig);
      await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
        params: { path: { after: a, before: b } }, body: { intent: { description: "she turns. she smiles" }, keyIds: [] },
      }));
      await descChanged.waitFor({ state: "detached" });

      // Changing description again must NOT reopen a conflict prompt for the reverted suggestion.
      await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
        params: { path: { after: a, before: b } }, body: { intent: { description: "they run" }, keyIds: [] },
      }));
      await first.waitFor({ state: "detached" });
      assert.equal(await descChanged.count(), 0);

      // 2. Discarded new suggestion response shows a visible notice during the conflict prompt.
      await intentField("Description").fill("she turns. she smiles");
      await pressSaveIntent();
      await suggestBtn.click();
      await first.waitFor();
      await first.fill("she pauses");

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/jobs", async (route) => {
        if (route.request().method() === "POST") await gate;
        await route.continue();
      });
      try {
        const asked = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname === "/jobs");
        await suggestBtn.click();
        await asked;
        await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
          params: { path: { after: a, before: b } }, body: { intent: { description: "they leave" }, keyIds: [] },
        }));
        await descChanged.waitFor();
        release();
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.getByTestId("intent-card").getByRole("status").filter({ hasText: /not applied/i }).waitFor();
      await descChanged.getByRole("button", { name: "Drop it" }).click();
      await descChanged.waitFor({ state: "detached" });

      // 3. Unedited suggestions are named in dropped-inputs when another client deletes a cut of the gap.
      await intentField("Description").fill("she turns. she smiles");
      await pressSaveIntent();
      await suggestBtn.click();
      await page.getByLabel(/^Suggested step 2/).waitFor();
      await call(env.client.api.POST("/cuts/delete", { body: { ids: [b] } }));
      const line = dropped().filter({ hasText: `The cuts changed and the gap ${a}→${b} is gone.` });
      await line.filter({ hasText: "a suggested step she turns" }).filter({ hasText: "a suggested step she smiles" }).waitFor();
    });
  });
}
