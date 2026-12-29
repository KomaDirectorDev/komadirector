// Fill on screen while a project is opened: the core can refuse the automatic gap classification because the switch
// is not over. The test gives that refusal and holds the answer of the switch itself, so nothing depends on
// how fast either is.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait } from "./harness.ts";
import { QUIET_MS, SWITCH_REASON, openHeld as openHeldIn, refuseForSwitch, showsProject, switchRefusal } from "./refused-switch.ts";

for (const name of browserNames) {
  describe(`gap classification during a project switch (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page!: Page;
    let first: string;
    let next: string;
    const releasers: (() => void)[] = [];
    afterEach(saveOnFailure(() => page, `classify-switch (${name})`));
    afterEach(async () => {
      await unrouteAndWait(page, releasers.splice(0));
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

    const folder = async () => (await call(env.client.api.GET("/project"))).folder;
    const openInCore = (target: string) => call(env.client.api.POST("/project/open", { body: { folder: target } }));
    const shows = (target: string) => showsProject(page, target);
    const gapButton = (n: number) => page.getByTestId("gap-select").nth(n);
    const failure = () => page.getByTestId("gap-classify-error");
    const waiting = () => page.getByTestId("gap-class-select").locator("option", { hasText: "Classifying…" });

    /** Shows `first` in Fill, classified; `next`, with three cuts, was never on screen. */
    const start = async () => {
      await projectWithCuts(env, 3);
      next = await folder();
      await projectWithCuts(env, 2);
      first = await folder();
      page = await openUi(browser, env);
      await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
      await page.getByTestId("fill-workspace").waitFor();
      await settleShownGap(env, page);
    };

    /** Refuses the first `times` classifications; the bodies of all of them. */
    const refuse = (times: number) => refuseForSwitch(page, env, "/jobs", times);
    const gapsOf = (asked: unknown[]) => asked.map((body) => (body as { gap: string[] }).gap.join("->"));
    const openHeld = () => openHeldIn(page, next, "/jobs", releasers);

    test("it is asked for again when the switch is over, without an error in between", async () => {
      await start();
      const asked = await refuse(1);
      const endSwitch = await openHeld();
      await page.waitForTimeout(QUIET_MS);
      assert.deepEqual(gapsOf(asked), ["c001->c002"], "not while the switch is under way");
      assert.equal(await failure().count(), 0);
      assert.equal(await waiting().count(), 1);
      await endSwitch();
      await settleShownGap(env, page);
      assert.deepEqual(gapsOf(asked), ["c001->c002", "c001->c002"]);
      assert.equal(await failure().count(), 0);
    });

    test("leaving the gap drops it; the gap is classified when it is shown again", async () => {
      await start();
      const asked = await refuse(1);
      const endSwitch = await openHeld();
      await gapButton(1).click();
      await endSwitch();
      await settleShownGap(env, page);
      await page.waitForTimeout(QUIET_MS);
      assert.deepEqual(gapsOf(asked), ["c001->c002", "c002->c003"]);
      await gapButton(0).click();
      await settleShownGap(env, page);
      assert.deepEqual(gapsOf(asked), ["c001->c002", "c002->c003", "c001->c002"]);
    });

    test("left and shown again before the first answer: Classify does not show while it waits", async () => {
      await start();
      const asked = await refuse(0);
      let refuseNow!: () => void;
      const gate = new Promise<void>((resolve) => (refuseNow = resolve));
      releasers.push(refuseNow);
      const sent = page.waitForRequest((r) => r.method() === "POST" && new URL(r.url()).pathname === "/jobs");
      let held = false;
      await page.route("**/jobs", async (route) => {
        // The page also reads the job list from this path.
        if (held || route.request().method() !== "POST") return route.fallback();
        held = true;
        await gate;
        await route.fulfill(switchRefusal(env));
      });
      await openInCore(next);
      await sent;
      await shows(next);
      await gapButton(1).click();
      await settleShownGap(env, page);
      await gapButton(0).click();
      await waiting().waitFor({ state: "attached", timeout: 5_000 });
      assert.equal(await page.getByTestId("gap-classify").count(), 0);
      refuseNow();
      await settleShownGap(env, page);
      assert.deepEqual(gapsOf(asked), ["c002->c003", "c001->c002"], "one more after the refused one");
      assert.equal(await failure().count(), 0);
    });

    test("another project shown meanwhile: nothing is asked for the last one", async () => {
      await start();
      const asked = await refuse(1);
      const endSwitch = await openHeld();
      await openInCore(first);
      await shows(first);
      await endSwitch();
      await page.waitForTimeout(QUIET_MS);
      await shows(first);
      assert.deepEqual(gapsOf(asked), ["c001->c002"]);
      assert.equal(await failure().count(), 0);
    });

    test("refused every time: it stops with the reason, and a click on Classify asks once", async () => {
      await start();
      const asked = await refuse(Infinity);
      await openInCore(next);
      await shows(next);
      await failure().filter({ hasText: SWITCH_REASON }).waitFor({ timeout: 15_000 });
      assert.equal(asked.length, 5, "the first try and four more");
      await page.getByTestId("gap-classify").click();
      await page.waitForFunction(() => document.querySelector("[data-testid=gap-classify-error]") !== null);
      await page.waitForTimeout(QUIET_MS);
      assert.equal(asked.length, 6);
      assert.equal(await failure().count(), 1);
      await unrouteAndWait(page);
      await page.getByTestId("gap-classify").click();
      await settleShownGap(env, page);
      assert.equal(await failure().count(), 0);
    });
  });
}
