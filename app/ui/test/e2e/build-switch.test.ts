// Timeline on screen while a project with cuts and no timeline is opened: the core can refuse the one automatic build
// because the switch is not over. The test gives that refusal and holds the answer of the switch itself.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait } from "./harness.ts";
import { QUIET_MS, SWITCH_REASON, openHeld as openHeldIn, refuseForSwitch, showsProject } from "./refused-switch.ts";

const BUILD = "/timeline/build";

for (const name of browserNames) {
  describe(`automatic timeline build during a project switch (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page!: Page;
    let first: string;
    let next: string;
    const releasers: (() => void)[] = [];
    afterEach(saveOnFailure(() => page, `build-switch (${name})`));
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

    const view = () => call(env.client.api.GET("/project"));
    const buildInCore = async (folder: string) => call(env.client.api.POST(BUILD, { body: { folder } }));
    const openInCore = (folder: string) => call(env.client.api.POST("/project/open", { body: { folder } }));
    const shows = (folder: string) => showsProject(page, folder);
    const clips = () => page.getByRole("list", { name: "Main track" }).getByRole("listitem");
    const failure = () => page.locator(".timeline-workspace > p.error");
    const building = () => page.getByText("Building the timeline…", { exact: true });
    const openHeld = () => openHeldIn(page, next, BUILD, releasers);

    /** Shows `first`, which has a timeline, in Timeline; `next`, with three cuts and no timeline, was never on screen. */
    const start = async () => {
      await projectWithCuts(env, 3);
      next = (await view()).folder;
      await projectWithCuts(env, 2);
      first = (await view()).folder;
      await buildInCore(first);
      page = await openUi(browser, env);
      await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
      await page.getByTestId("fill-workspace").waitFor();
      await settleShownGap(env, page); // an unfinished job would make Open ask first
      await page.getByTestId("workspace-timeline").click();
      await clips().nth(1).waitFor();
    };

    test("it is asked for again when the switch is over, without an error in between", async () => {
      await start();
      const asked = await refuseForSwitch(page, env, BUILD, 1);
      const endSwitch = await openHeld();
      await page.waitForTimeout(QUIET_MS);
      assert.equal(asked.length, 1, "not while the switch is under way");
      assert.equal(await failure().count(), 0);
      assert.equal(await building().count(), 1);
      await endSwitch();
      await clips().nth(2).waitFor();
      await page.waitForTimeout(QUIET_MS);
      assert.equal(asked.length, 2);
      assert.equal(await failure().count(), 0);
    });

    test("a timeline made meanwhile is shown, and nothing is built over it", async () => {
      await start();
      const asked = await refuseForSwitch(page, env, BUILD, 1);
      const endSwitch = await openHeld();
      await buildInCore(next);
      await clips().nth(2).waitFor();
      const { revision } = await view();
      await endSwitch();
      await page.waitForTimeout(QUIET_MS);
      assert.equal(asked.length, 1);
      assert.equal((await view()).revision, revision);
      assert.equal(await failure().count(), 0);
      assert.equal(await page.getByRole("button", { name: "Rebuild from cuts and chosen gaps" }).isEnabled(), true);
    });

    test("a timeline made while the further try is on its way: the core refuses that try", async () => {
      await start();
      let revision = -1;
      await page.route(`**${BUILD}`, async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        await buildInCore(next);
        revision = (await view()).revision;
        await route.continue();
      });
      const asked = await refuseForSwitch(page, env, BUILD, 1);
      const endSwitch = await openHeld();
      const answer = page.waitForResponse((r) => r.request().method() === "POST" && new URL(r.url()).pathname === BUILD);
      await endSwitch();
      assert.equal((await answer).status(), 409);
      await clips().nth(2).waitFor();
      await page.waitForTimeout(QUIET_MS);
      assert.equal(asked.length, 2);
      assert.equal((await view()).revision, revision, "the timeline made meanwhile was not replaced");
      assert.equal(await failure().count(), 0);
    });

    test("leaving Timeline drops it; coming back builds", async () => {
      await start();
      const asked = await refuseForSwitch(page, env, BUILD, 1);
      const endSwitch = await openHeld();
      await page.getByTestId("workspace-arrange").click();
      await endSwitch();
      await page.waitForTimeout(QUIET_MS);
      assert.equal(asked.length, 1);
      assert.deepEqual((await view()).project.timeline, []);
      await page.getByTestId("workspace-timeline").click();
      await clips().nth(2).waitFor();
      assert.equal(asked.length, 2);
      assert.equal(await failure().count(), 0);
    });

    test("another project shown meanwhile: nothing is built for the last one", async () => {
      await start();
      const asked = await refuseForSwitch(page, env, BUILD, 1);
      const endSwitch = await openHeld();
      await openInCore(first);
      await shows(first);
      await endSwitch();
      await page.waitForTimeout(QUIET_MS);
      await shows(first);
      assert.equal(asked.length, 1);
      assert.equal(await failure().count(), 0);
    });

    test("refused every time: it stops with the reason, and a click on Build asks once", async () => {
      await start();
      const asked = await refuseForSwitch(page, env, BUILD, Infinity);
      await openInCore(next);
      await shows(next);
      await failure().filter({ hasText: SWITCH_REASON }).waitFor({ timeout: 15_000 });
      assert.equal(asked.length, 5, "the first try and four more");
      const build = page.getByRole("button", { name: "Build from cuts and chosen gaps", exact: true });
      await build.click();
      await page.waitForTimeout(QUIET_MS);
      assert.equal(asked.length, 6);
      assert.equal(await failure().count(), 1);
      await unrouteAndWait(page);
      await build.click();
      await clips().nth(2).waitFor();
      assert.equal(await failure().count(), 0);
    });
  });
}
