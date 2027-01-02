// What the user is editing when the project changes from elsewhere in the same app, in Chromium and WebKit: page
// splits while the page's own segmentation ends, the input for a gap that the assistant takes away by moving cuts, and a
// key offset while the assistant moves the key, and the fields of an intent that the assistant saves too.
// The assistant is the core's scripted test agent (core/tests/fake_acp_agent.py), so the change goes its real way.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import { rm } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { seedFlipbook } from "../../../test/flipbook-fixture.ts";
import { BROWSERS, type Env, browserNames, cutOrder, fetchRoute, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

/** Each test has this long: one that waits for something that never comes fails instead of holding the run. */
const LIMIT = { timeout: 90_000 };
const coreDir = path.resolve(import.meta.dirname, "../../../../core");
const agentCommand = [developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")];

// Suggested steps must come from the deterministic fake even on a developer's machine.
delete process.env.GEMINI_API_KEY;

for (const name of browserNames) {
  describe(`edits while the project changes (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 3);
      browser = await BROWSERS[name]!.launch({ headless: true });
      page = await openUi(browser, env);
      page.setDefaultTimeout(15_000);
      await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
    });
    afterEach(saveOnFailure(() => page, `edits-kept (${name})`));
    afterEach(async () => {
      if (!env) return;
      // A test that failed in between leaves the queue paused.
      await call(env.client.api.POST("/jobs/resume"));
      await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const project = async () => (await call(env.client.api.GET("/project"))).project;
    /** Waits at most 20 s until `read` answers something; if it never does, the error says what `saw` answers. */
    const until = async <T,>(what: string, read: () => Promise<T | undefined>, saw?: () => Promise<string>): Promise<T> => {
      const deadline = Date.now() + 20_000;
      for (;;) {
        const value = await read();
        if (value !== undefined) return value;
        if (Date.now() > deadline) throw new Error(`waited 20 s: ${what}${saw ? `; saw ${await saw()}` : ""}`);
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
    };
    /** Opens a new project with `cuts` cuts in the page. */
    const newProject = async (cuts: number) => {
      // The folder is imported whole: images left by a project with more cuts would be cuts here too.
      await rm(path.join(env.work, "images"), { recursive: true, force: true });
      await projectWithCuts(env, cuts);
      assert.equal((await cutOrder(env)).length, cuts);
      const { folder } = await call(env.client.api.GET("/project"));
      await page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor();
    };

    const polygons = async () => (await project()).pages[0]!.splits.map((s) => s.polygon);
    const shapes = () => page.getByTestId("split-polygon").evaluateAll((all) => all.map((one) => one.getAttribute("points")));
    /** Waits until the page draws exactly `splits`. */
    const draws = (splits: number[][][]) => page.waitForFunction(
      (expected) => JSON.stringify([...document.querySelectorAll("[data-testid=split-polygon]")].map((one) => one.getAttribute("points"))) === expected,
      JSON.stringify(splits.map((polygon) => polygon.map((point) => point.join(",")).join(" "))));
    const changed = () => page.getByTestId("saved-splits-changed");
    const apply = () => page.getByTestId("apply-splits");
    /** Opens a page that has one saved split, after `cuts` other cuts. */
    const openedPage = async (cuts: number) => {
      await newProject(cuts);
      await page.getByTestId("workspace-arrange").click();
      const [file] = await writeImages(path.join(env.work, `page-${Date.now()}`), 1, "page");
      const imported = await call(env.client.api.POST("/pages/import", { body: { path: file! } }));
      await call(env.client.api.PUT("/pages/{page_id}/splits", {
        params: { path: { page_id: imported.page.id } }, body: { polygons: [[[2, 2], [30, 2], [30, 30], [2, 30]]], cutIds: [null] },
      }));
      await page.getByTestId("open-page-view").click();
      await page.waitForFunction(() => document.querySelectorAll("[data-testid=split-polygon]").length === 1);
      await page.getByTestId("segment-plugin-select").selectOption("segment.fake-gutters");
      return imported.page.id;
    };
    /** Opens a page and starts its segmentation with the core's queue paused. */
    const segmenting = async () => {
      await openedPage(2);
      await call(env.client.api.POST("/jobs/pause"));
      await page.getByTestId("run-segment").click();
      await until("the segmentation is queued", async () =>
        (await call(env.client.api.GET("/jobs"))).jobs.find((job) => job.pluginId === "segment.fake-gutters" && job.state === "queued"));
      const old = await polygons();
      /** Lets the segmentation end and answers the splits it saved, once the page is done with it. */
      return async () => {
        await call(env.client.api.POST("/jobs/resume"));
        await page.getByTestId("segmenting-status").waitFor({ state: "detached" });
        const now = await polygons();
        assert.notDeepEqual(now, old, "the segmentation saved other splits");
        return now;
      };
    };

    test("splits edited while the segmentation runs stay; Apply works once the user keeps them", LIMIT, async () => {
      const finish = await segmenting();
      await page.getByTestId("add-split").click();
      const mine = await shapes();
      assert.equal(mine.length, 2);
      const later = await finish();
      await changed().filter({ hasText: "Yours are still shown and not applied." }).waitFor();
      assert.deepEqual(await shapes(), mine);
      assert.equal(await page.locator("[data-testid=split-polygon][data-selected=true]").getAttribute("data-split-index"), "1", "the same split is selected");
      assert.equal(await apply().isDisabled(), true, "nothing goes over the saved ones before the user chose");
      await page.getByTestId("split-vertical").click(); // still edited on, without an answer to the question
      assert.equal((await shapes()).length, 3);
      assert.equal(await changed().count(), 1);

      await changed().getByRole("button", { name: "Keep mine" }).click();
      await changed().waitFor({ state: "detached" });
      assert.equal((await shapes()).length, 3);
      assert.deepEqual(await polygons(), later, "keeping them applies nothing yet");
      await apply().click();
      await apply().filter({ hasText: /^Apply splits$/ }).waitFor();
      assert.equal(await page.getByTestId("split-error").count(), 0);
      assert.equal((await polygons()).length, 3);
    });

    test("the saved splits can be taken instead; without edits they show without a question", LIMIT, async () => {
      const finish = await segmenting();
      await page.getByTestId("add-split").click();
      const later = await finish();
      await changed().getByRole("button", { name: "Take the saved ones" }).click();
      await changed().waitFor({ state: "detached" });
      await draws(later);
      await apply().filter({ hasText: /^Apply splits$/ }).waitFor();
      assert.deepEqual(await polygons(), later);

      const again = await segmenting();
      const saved = await again();
      await draws(saved);
      assert.equal(await changed().count(), 0);
      await apply().filter({ hasText: /^Apply splits$/ }).waitFor();
    });

    const running = () => page.getByTestId("segmenting-status");
    const polygonsShown = (count: number) =>
      page.waitForFunction((n) => document.querySelectorAll("[data-testid=split-polygon]").length === n, count);
    /** Waits for the answer to the splits a page saves: "from-run" are those of a segmentation. */
    const splitsSaved = (pageId: string, what: "splits" | "splits/from-run") =>
      page.waitForResponse((response) => response.request().method() !== "OPTIONS" && response.url().endsWith(`/pages/${pageId}/${what}`) && response.status() === 200);

    test("a segmentation belongs to its page: another one runs and applies its own, and the result goes to the first", LIMIT, async () => {
      await segmenting();
      const old = await polygons();
      const [file] = await writeImages(path.join(env.work, `second-${Date.now()}`), 1, "second");
      await call(env.client.api.POST("/pages/import", { body: { path: file! } }));
      const pages = page.getByTestId("page-select");
      await pages.waitFor();
      const [first, second] = (await project()).pages.map((p) => p.id);

      await pages.selectOption(second!);
      await polygonsShown(0);
      assert.equal(await running().count(), 0, "nothing runs on this page");
      await page.locator("[data-testid=run-segment]:enabled").waitFor();
      await page.getByTestId("add-split").click();
      await polygonsShown(1);
      const own = splitsSaved(second!, "splits");
      await page.locator("[data-testid=apply-splits]:enabled").click();
      await own;
      await apply().filter({ hasText: /^Apply splits$/ }).waitFor();

      await pages.selectOption(first!);
      await draws(old);
      await running().filter({ hasText: "Running segment.fake-gutters" }).waitFor();
      assert.equal(await apply().isDisabled(), true, "off while its segmentation runs");

      await pages.selectOption(second!);
      await running().waitFor({ state: "detached" });
      const kept = await shapes();
      const result = splitsSaved(first!, "splits/from-run");
      await call(env.client.api.POST("/jobs/resume"));
      await result;
      const now = (await project()).pages;
      assert.notDeepEqual(now[0]!.splits.map((s) => s.polygon), old, "the result is on its page");
      assert.equal(now[1]!.splits.length, 1);
      assert.deepEqual(await shapes(), kept, "nothing changes on the page shown");
      assert.equal(await changed().count(), 0);

      await pages.selectOption(first!);
      await draws(now[0]!.splits.map((s) => s.polygon));
      await page.locator("[data-testid=apply-splits]:enabled").waitFor();
      assert.equal(await running().count(), 0);
    });

    test("after ← Grid the result still reaches its page, unless its cuts got work meanwhile: then the page says so", LIMIT, async () => {
      await segmenting();
      const { id } = (await project()).pages[0]!;
      const toGrid = async () => {
        await page.getByTestId("back-to-grid").click();
        await page.getByTestId("cut-count").waitFor();
      };
      await toGrid();
      const result = splitsSaved(id, "splits/from-run");
      await call(env.client.api.POST("/jobs/resume"));
      await result;
      const saved = await polygons();
      await page.getByTestId("open-page-view").click();
      await draws(saved);
      await page.locator("[data-testid=apply-splits]:enabled").waitFor();
      assert.equal(await running().count(), 0);

      await segmenting();
      const old = await polygons();
      await toGrid();
      const cuts = (await project()).cuts.map((cut) => cut.id);
      await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", {
        params: { path: { after: cuts.at(-2)!, before: cuts.at(-1)! } }, body: { text: "she turns around" },
      }));
      // The cut imported after it shows that the page has read the gap too.
      const [file] = await writeImages(path.join(env.work, `later-${Date.now()}`), 1, "later");
      await call(env.client.api.POST("/cuts/import", { body: { files: [file!] } }));
      await page.getByTestId("cut-count").filter({ hasText: `${cuts.length + 1} cuts` }).waitFor();
      await call(env.client.api.POST("/jobs/resume"));
      await until("the segmentation is over", async () =>
        (await call(env.client.api.GET("/jobs"))).jobs.every((job) => job.state !== "queued" && job.state !== "running") || undefined);
      await page.getByTestId("open-page-view").click();
      await page.getByTestId("split-error").filter({ hasText: "Not applied: work was added to cuts of this page" }).waitFor();
      assert.deepEqual(await polygons(), old);
      await page.locator("[data-testid=apply-splits]:enabled").waitFor();
      assert.equal(await running().count(), 0);
    });

    test("looking into Fill while a segmentation runs does not keep its result out", LIMIT, async () => {
      const id = await openedPage(1); // Fill shows the gap at the cut of the page then
      const old = await polygons();
      // Its own request is held, not the queue: Fill's classification has to run meanwhile.
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/jobs", async (route) => {
        if (route.request().postData()?.includes("segment.fake-gutters")) await gate;
        await route.continue();
      });
      try {
        await page.getByTestId("run-segment").click();
        await running().waitFor();
        await page.getByTestId("workspace-fill").click();
        await settleShownGap(env, page);
        const { gaps, pages } = await project();
        assert.ok(gaps.some((gap) => gap.before === pages[0]!.splits[0]!.cutId && gap.gapClass?.by), "Fill made a record for the gap of the page");
        const result = splitsSaved(id, "splits/from-run");
        release();
        await result;
      } finally {
        await unrouteAndWait(page, release);
      }
      const saved = await polygons();
      assert.notDeepEqual(saved, old);
      await page.getByTestId("workspace-arrange").click();
      await draws(saved);
      await page.locator("[data-testid=apply-splits]:enabled").waitFor();
      assert.equal(await running().count(), 0);
      assert.equal(await page.getByTestId("split-error").count(), 0);
    });

    test("preprocessing steps added while a segmentation runs keep its result out; the page and the next question name them", LIMIT, async () => {
      await openedPage(1);
      const old = await polygons();
      const cutId = (await project()).pages[0]!.splits[0]!.cutId!;
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/jobs", async (route) => {
        if (route.request().postData()?.includes("segment.fake-gutters")) await gate;
        await route.continue();
      });
      try {
        await page.getByTestId("run-segment").click();
        await running().waitFor();
        await page.getByTestId("back-to-grid").click();
        await page.locator(`[data-testid=cut-cell][data-cut-id="${cutId}"]`).click();
        await page.getByTestId("preprocess-plugin-select").selectOption("preprocess.fake-tone");
        await page.getByTestId("preprocess-add-step").click();
        await page.getByTestId("preprocess-step").waitFor();
        await page.getByTestId("open-page-view").click();
        await running().waitFor();
        release();
        await page.getByTestId("split-error").filter({ hasText: "while the segmentation ran (preprocessing steps)" }).waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
      const kept = await project();
      assert.deepEqual(kept.pages[0]!.splits.map((s) => s.polygon), old);
      assert.deepEqual(kept.cuts.find((cut) => cut.id === cutId)?.preprocess.map((step) => step.pluginId), ["preprocess.fake-tone"]);

      const asked = new Promise<string>((resolve) => page.once("dialog", (dialog) => {
        resolve(dialog.message());
        void dialog.dismiss();
      }));
      await page.getByTestId("run-segment").click();
      assert.match(await asked, /will replace 1 cut\(s\) that have .*preprocessing steps/);
      assert.equal(await running().count(), 0, "nothing runs after No");
    });

    const dropped = () => page.getByTestId("dropped-inputs");
    const shownGap = (key: string) => page.locator(`[data-testid=gap-row][data-gap-key="${key}"][data-active=true]`).waitFor();
    const assistant = () => call(env.client.api.GET("/assistant"));
    /** The assistant's state and its entries by kind and status, without their text. */
    const assistantSeen = async () => {
      const { state, entries } = await assistant();
      return `the assistant ${state} with ${entries.map(({ kind, status }) => (status ? `${kind} ${status}` : kind)).join(", ") || "no entries"}`;
    };
    const assistantReady = () =>
      until("the assistant is ready", async () => (await assistant()).state === "ready" || undefined, assistantSeen);
    /** Puts keys in the first gap, with a timeline: their offsets can be typed then. */
    const seedKeys = async () => {
      await seedFlipbook(env.client);
      await call(env.client.api.POST("/timeline/build", { body: { folder: (await call(env.client.api.GET("/project"))).folder } }));
    };
    /** Shows the first gap of a new project in Fill, with the assistant started. */
    const withAssistant = async (cuts: number, seed?: () => Promise<unknown>) => {
      await newProject(cuts);
      await seed?.();
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      return startAssistant();
    };
    /** Starts the assistant in the project that is open, and answers its cuts. */
    const startAssistant = async () => {
      const { opening } = await call(env.client.api.GET("/project"));
      await call(env.client.api.POST("/assistant/start", { body: { command: agentCommand }, headers: { "X-Project-Opening": opening } }));
      await assistantReady();
      return (await cutOrder(env)) as [string, string, string, string, ...string[]];
    };
    /** The assistant calls this change tool of the app; the user allows it. */
    const assistantDoes = async (tool: string, args: Record<string, unknown>) => {
      const { opening } = await call(env.client.api.GET("/project"));
      await call(env.client.api.POST("/assistant/prompt", {
        body: { text: `tool ${tool} ${JSON.stringify(args)}` }, headers: { "X-Project-Opening": opening },
      }));
      const card = await until(`the assistant asks for ${tool}`, async () =>
        (await assistant()).entries.find((entry) => entry.kind === "approval" && entry.status === "pending"), assistantSeen);
      // Not with the card's button: the mask editor covers it.
      await call(env.client.api.POST("/assistant/approvals/{entry_id}", {
        params: { path: { entry_id: card.id } }, body: { allow: true, threadInstance: card.threadInstance ?? null },
      }));
      await assistantReady();
    };
    /** The assistant puts the cuts in this order. */
    const reorder = async (order: string[]) => {
      await assistantDoes("reorder_cuts", { order });
      assert.deepEqual(await cutOrder(env), order);
    };
    const savedOffset = async (id: string) => (await project()).keys.find((key) => key.id === id)?.timeFrames;
    /** The assistant moves the key; waits until the page draws it there. */
    const moveKey = async (id: string, timeFrames: number) => {
      await assistantDoes("set_key_time", { key_id: id, time_frames: timeFrames });
      assert.equal(await savedOffset(id), timeFrames);
      await page.locator(`[data-testid=key-marker][data-key="${id}"][aria-valuenow="${timeFrames}"]`).waitFor();
    };
    /** Shows a gap with keys, with the assistant started, and types `text` as the offset of its first key. */
    const typeKeyOffset = async (text: string) => {
      await withAssistant(5, seedKeys);
      const [key, other] = (await project()).keys;
      await page.locator("[data-testid=key-offset-input]:enabled").waitFor();
      await page.locator(`[data-testid=key-marker][data-key="${key!.id}"]`).focus();
      await page.getByTestId("key-offset-input").fill(text);
      return { id: key!.id, other: other!.id };
    };
    const offsetChanged = () => page.getByTestId("saved-offset-changed");

    test("an offset typed for a key that the assistant moves stays; Move works once the user keeps it", LIMIT, async () => {
      const { id, other } = await typeKeyOffset("5");
      const offset = page.getByTestId("key-offset-input");
      const moveButton = page.getByTestId("key-offset-apply");
      await moveKey(id, 4);
      await offsetChanged().filter({ hasText: `The saved offset of key ${id} changed while you were editing (now 4). Yours (5) is kept and not applied.` }).waitFor();
      assert.equal(await offset.inputValue(), "5");
      assert.equal(await moveButton.isDisabled(), true, "nothing goes over the saved one before the user chose");
      await offset.press("Enter");
      await offset.fill("2"); // still edited on, without an answer to the question
      assert.equal(await moveButton.isDisabled(), true);
      await page.locator(`[data-testid=key-marker][data-key="${other}"]`).focus();
      assert.equal(await offsetChanged().count(), 1, "also while another key is selected");
      await page.locator(`[data-testid=key-marker][data-key="${id}"]`).focus();
      await page.getByTestId("workspace-timeline").click();
      await page.getByTestId("save-notice").filter({ hasText: "a key offset (Move)" }).waitFor();

      await offsetChanged().getByRole("button", { name: "Keep mine" }).click();
      await offsetChanged().waitFor({ state: "detached" });
      assert.equal(await offset.inputValue(), "2");
      assert.equal(await savedOffset(id), 4, "keeping it moves nothing yet");
      await moveButton.click();
      await page.locator(`[data-testid=key-marker][data-key="${id}"][aria-valuenow="2"]:not(.typed)`).waitFor();
      assert.equal(await savedOffset(id), 2);
      assert.equal(await offsetChanged().count(), 0);
    });

    test("the saved offset can be taken instead; one saved as typed hides the question, and with nothing typed it follows without a question", LIMIT, async () => {
      const { id } = await typeKeyOffset("5");
      const offset = page.getByTestId("key-offset-input");
      await moveKey(id, 4);
      await offsetChanged().getByRole("button", { name: "Take the saved one" }).click();
      await offsetChanged().waitFor({ state: "detached" });
      assert.equal(await offset.inputValue(), "4");
      assert.equal(await savedOffset(id), 4);

      // With nothing typed, another move updates the field without a question.
      await moveKey(id, 3);
      assert.equal(await offset.inputValue(), "3");
      assert.equal(await offsetChanged().count(), 0);

      // When saved matches what was typed, the banner hides and nothing is unapplied,
      // but a subsequent external move keeps the typed text and asks instead of overwriting it.
      await offset.fill("5");
      await moveKey(id, 5);
      await page.locator(`[data-testid=key-marker][data-key="${id}"]:not(.typed)`).waitFor();
      assert.equal(await offsetChanged().count(), 0);
      await moveKey(id, 4);
      await offsetChanged().filter({ hasText: "(now 4). Yours (5)" }).waitFor();
      assert.equal(await offset.inputValue(), "5");
      await offsetChanged().getByRole("button", { name: "Take the saved one" }).click();
      await offsetChanged().waitFor({ state: "detached" });
      assert.equal(await offset.inputValue(), "4");
      await page.getByTestId("workspace-timeline").click();
      await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor();
    });

    test("a prompt and an offset typed for a gap that the assistant takes away are named with their text", LIMIT, async () => {
      const [a, b, c, ...others] = await withAssistant(5, seedKeys);
      const [key] = (await project()).keys;
      await page.locator("[data-testid=key-offset-input]:enabled").waitFor();
      await page.getByTestId("key-offset-input").fill("2");
      await page.getByTestId("fill-advanced-toggle").click();
      await page.getByTestId("gap-prompt").fill("she turns around");
      await reorder([b, c, ...others, a]);
      await shownGap(`${b}->${c}`);
      const line = dropped().filter({ hasText: `The cuts changed and the gap ${a}→${b} is gone.` });
      await line.filter({ hasText: `the offset of key ${key!.id} 2` }).filter({ hasText: "the prompt she turns around" }).waitFor();
      await page.keyboard.type(" and on"); // the user was still typing
      assert.equal(await page.getByTestId("gap-prompt").inputValue(), "", "it does not move into another gap");

      // Told once: nothing is left that stops leaving, and the line waits for the user.
      await page.getByTestId("workspace-timeline").click();
      await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor();
      assert.equal(await page.getByTestId("save-notice").count(), 0);
      await page.getByTestId("workspace-fill").click();
      await line.waitFor();
      await page.getByTestId("dismiss-dropped-inputs").click();
      await dropped().waitFor({ state: "detached" });
      // The gap comes back with what is saved, not with the old input.
      await reorder([a, b, c, ...others]);
      await page.locator(`[data-testid=gap-row][data-gap-key="${a}->${b}"] [data-testid=gap-select]`).click();
      await shownGap(`${a}->${b}`);
      assert.equal(await page.getByTestId("key-offset-input").inputValue(), "3");
    });

    test("a gap nobody chose stays on screen with its input when the assistant puts a cut in front of it", LIMIT, async () => {
      const [a, b, c, ...others] = await withAssistant(5, seedKeys);
      const offset = page.getByTestId("key-offset-input");
      await page.locator("[data-testid=key-offset-input]:enabled").waitFor();
      await offset.fill("2");
      await reorder([c, a, b, ...others]);
      await page.locator(`[data-testid=gap-row][data-gap-key="${c}->${a}"]`).waitFor(); // the new order is drawn
      await shownGap(`${a}->${b}`);
      assert.equal(await offset.inputValue(), "2");
      assert.equal(await dropped().count(), 0);
    });

    test("the same for a project that already has cuts and is opened while Fill is shown", LIMIT, async () => {
      await newProject(5);
      await seedKeys();
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const { folder } = await call(env.client.api.GET("/project"));
      await newProject(3);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);

      await call(env.client.api.POST("/project/open", { body: { folder } }));
      await page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor();
      await settleShownGap(env, page);
      const [a, b, c, ...others] = await startAssistant();
      const offset = page.getByTestId("key-offset-input");
      await page.locator("[data-testid=key-offset-input]:enabled").waitFor();
      await offset.fill("2");
      await reorder([c, a, b, ...others]);
      await page.locator(`[data-testid=gap-row][data-gap-key="${c}->${a}"]`).waitFor(); // the new order is drawn
      await shownGap(`${a}->${b}`);
      assert.equal(await offset.inputValue(), "2");
    });

    test("an intent edited on while it is saved is named once that is over, and stops nothing", LIMIT, async () => {
      const [a, b, c, d] = await withAssistant(4);
      const intent = page.getByTestId("intent-card").locator("textarea").first();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/intent", async (route) => {
        await gate;
        await route.continue();
      });
      try {
        await intent.fill("rain");
        const asked = page.waitForRequest("**/gaps/*/*/intent");
        await page.getByRole("button", { name: "Save intent" }).click();
        await asked;
        await intent.fill("rain and wind");
        await reorder([b, c, d, a]);
        await shownGap(`${b}->${c}`);
        assert.equal(await dropped().count(), 0, "not before the core has answered");
      } finally {
        await unrouteAndWait(page, release);
      }
      await dropped().filter({ hasText: `the gap ${a}→${b} is gone. Not applied, so dropped: the intent rain and wind.` }).waitFor();
      await page.getByTestId("workspace-timeline").click();
      await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor({ timeout: 5_000 });
      assert.equal(await page.getByTestId("save-notice").count(), 0);
    });

    test("an intent is named with its text; with nothing typed the gap changes without a line", LIMIT, async () => {
      const [a, b, c, d] = await withAssistant(4);
      await reorder([b, c, d, a]);
      await shownGap(`${b}->${c}`);
      assert.equal(await dropped().count(), 0);
      await page.getByTestId("intent-card").locator("textarea").first().fill("rain starts");
      await reorder([c, d, a, b]);
      await dropped().filter({ hasText: `the gap ${b}→${c} is gone. Not applied, so dropped: the intent rain starts.` }).waitFor();
    });

    test("a mask is named, and the prompt typed for it with its text", LIMIT, async () => {
      const [a, b, c, d] = await withAssistant(4);
      const cuts = (await project()).cuts;
      await call(env.client.api.POST("/jobs", { body: {
        pluginId: "generate.fake-blend", input: { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src, count: 1 }, gap: [a, b], seed: 3,
      } }));
      await page.getByTestId("candidate-item").first().click();
      await page.getByTestId("candidate-mask").click();
      await page.locator("[data-testid=mask-invert]:enabled").click();
      await page.locator("[data-testid=mask-undo]:enabled").waitFor();
      await page.getByTestId("mask-prompt").fill("a red scarf");
      await reorder([b, c, d, a]);
      await shownGap(`${b}->${c}`);
      assert.equal(await page.getByTestId("mask-editor").count(), 0);
      await dropped().filter({ hasText: "dropped: the mask, the prompt of the masked area a red scarf." }).waitFor();
    });

    test("suggested intent steps whose gap the assistant takes away are named once with their text", LIMIT, async () => {
      const [a, b, c, d] = await withAssistant(4);
      const description = page.getByTestId("intent-card").locator("textarea").first();
      await description.fill("she turns. she smiles");
      await page.getByRole("button", { name: "Save intent" }).click();
      await page.locator("[data-testid=intent-card] button:disabled").filter({ hasText: "Save intent" }).waitFor();
      await page.getByRole("button", { name: "Suggest steps" }).click();
      const first = page.getByLabel(/^Suggested step 1/);
      await first.waitFor();
      await first.fill("she stops first");

      await reorder([b, c, d, a]);
      await shownGap(`${b}->${c}`);
      const line = dropped().filter({ hasText: `The cuts changed and the gap ${a}→${b} is gone.` });
      await line.filter({ hasText: "a suggested step she stops first" }).filter({ hasText: "a suggested step she smiles" }).waitFor();

      // Told once: nothing is left that stops leaving, and bringing the gap back does not restore them.
      await page.getByTestId("workspace-timeline").click();
      await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor();
      assert.equal(await page.getByTestId("save-notice").count(), 0);
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("dismiss-dropped-inputs").click();
      await dropped().waitFor({ state: "detached" });
      await reorder([a, b, c, d]);
      await page.locator(`[data-testid=gap-row][data-gap-key="${a}->${b}"] [data-testid=gap-select]`).click();
      await shownGap(`${a}->${b}`);
      assert.equal(await first.count(), 0);
    });

    test("an edited suggestion stays with a question when the assistant changes the description; unedited ones hide", LIMIT, async () => {
      const [a, b] = await withAssistant(4);
      const description = page.getByTestId("intent-card").locator("textarea").first();
      const first = page.getByLabel(/^Suggested step 1/);
      const second = page.getByLabel(/^Suggested step 2/);
      const descChanged = page.getByTestId("saved-description-changed");
      const addButton = page.getByRole("button", { name: "Add suggestion" });
      const suggestButton = page.getByRole("button", { name: "Suggest steps" });

      await description.fill("she turns. she smiles");
      await page.getByRole("button", { name: "Save intent" }).click();
      await page.locator("[data-testid=intent-card] button:disabled").filter({ hasText: "Save intent" }).waitFor();
      await suggestButton.click();
      await second.waitFor();
      await first.fill("she stops first");

      // The assistant changes the description: the edited suggestion stays and is counted; the unedited one hides.
      await assistantDoes("set_intent", { after: a, before: b, description: "they leave" });
      await descChanged.waitFor();
      assert.equal(await description.inputValue(), "they leave");
      assert.equal(await first.inputValue(), "she stops first");
      assert.equal(await second.count(), 0, "the unedited suggestion is hidden");
      assert.equal(await addButton.isDisabled(), true, "nothing is applied before the user chooses");
      assert.equal(await suggestButton.isDisabled(), true, "Suggest steps cannot drop the kept suggestion before the user chooses");
      assert.equal(await suggestButton.getAttribute("title"), "Choose whether to keep or drop your edited suggestions first");

      // Leaving still stops for the edited suggestion.
      await page.getByTestId("workspace-timeline").click();
      await page.getByTestId("save-notice").filter({ hasText: "the suggested steps (Add suggestion)" }).waitFor();

      // Keeping it enables Add suggestion and Suggest steps without applying it by itself.
      await first.fill("she pauses");
      assert.equal(await addButton.isDisabled(), true);
      assert.equal(await suggestButton.isDisabled(), true);
      await descChanged.getByRole("button", { name: "Keep mine" }).click();
      await descChanged.waitFor({ state: "detached" });
      assert.equal(await first.inputValue(), "she pauses");
      assert.equal(await page.getByLabel("Step 1", { exact: true }).count(), 0, "keeping applies nothing by itself");
      assert.equal(await addButton.isDisabled(), false);
      assert.equal(await suggestButton.isDisabled(), false);

      // A second external change asks again; Drop it drops it and lets leaving go at once.
      await assistantDoes("set_intent", { after: a, before: b, description: "they run" });
      await descChanged.waitFor();
      await descChanged.getByRole("button", { name: "Drop it" }).click();
      await descChanged.waitFor({ state: "detached" });
      assert.equal(await first.count(), 0);
      await page.getByTestId("workspace-timeline").click();
      await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor();
      await page.getByTestId("workspace-fill").click();

      // Unedited suggestions hide without a question when the assistant changes the description.
      await page.getByRole("button", { name: "Suggest steps" }).click();
      await first.waitFor();
      await assistantDoes("set_intent", { after: a, before: b, description: "quiet night" });
      await first.waitFor({ state: "detached" });
      assert.equal(await descChanged.count(), 0);

      // The user's own change of the description or Save intent never brings the question.
      await page.getByRole("button", { name: "Suggest steps" }).click();
      await first.waitFor();
      await first.fill("edited before own save");
      await page.getByLabel("Camera", { exact: true }).fill("pan left");
      await page.getByRole("button", { name: "Save intent" }).click();
      await page.locator("[data-testid=intent-card] button:disabled").filter({ hasText: "Save intent" }).waitFor();
      assert.equal(await descChanged.count(), 0);
      assert.equal(await first.inputValue(), "edited before own save");
      await description.fill("my own new description");
      assert.equal(await first.count(), 0);
      assert.equal(await descChanged.count(), 0);
    });

    /** A field of the intent card. The text of a filled textarea can count as part of its label, so that one is not found by it. */
    const intentField = (label: string) => label === "Description"
      ? page.getByTestId("intent-card").locator("textarea").first() : page.getByTestId("intent-card").getByLabel(label, { exact: true });
    const intentChanged = () => page.getByTestId("saved-intent-changed");
    const saveIntent = () => page.getByRole("button", { name: "Save intent" });
    /** Presses Save intent and waits until the core has saved it: the button is off already while it saves. */
    const pressSaveIntent = async () => {
      await Promise.all([
        page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/intent") && response.ok()),
        saveIntent().click(),
      ]);
      await page.locator("[data-testid=intent-card] button:disabled").filter({ hasText: "Save intent" }).waitFor();
    };
    const savedIntent = async (a: string, b: string) => {
      const intent = (await project()).gaps.find((gap) => gap.after === a && gap.before === b)?.intent;
      return { description: intent?.description, camera: intent?.camera, steps: intent?.steps?.map((step) => step.text) };
    };
    /** Waits until the page shows `text` in the field. */
    const shows = (label: string, text: string) => until(`${label} shows the new value`, async () => (await intentField(label).inputValue()) === text || undefined);

    test("an intent field the user did not change follows the assistant, and a save leaves it as it is saved", LIMIT, async () => {
      const [a, b] = await withAssistant(4);
      await intentField("Description").fill("she waits");
      await pressSaveIntent();
      await intentField("Camera").fill("pan left");
      await assistantDoes("set_intent", { after: a, before: b, description: "they leave", steps: [{ text: "she turns", at: 0.3 }] });
      await shows("Description", "they leave");
      assert.equal(await intentField("Step 1").inputValue(), "she turns");
      assert.equal(await intentField("Camera").inputValue(), "pan left");
      assert.equal(await intentChanged().count(), 0, "the assistant left the camera as it was");
      await pressSaveIntent();
      assert.deepEqual(await savedIntent(a, b), { description: "they leave", camera: "pan left", steps: ["she turns"] });
      assert.equal(await intentChanged().count(), 0);
    });

    test("an intent field changed by both waits for the user's choice; one saved as typed does not", LIMIT, async () => {
      const [a, b] = await withAssistant(4);
      const line = (field: string) => page.locator(`[data-testid=saved-intent-changed][data-field=${field}]`);
      await intentField("Description").fill("she turns. she smiles");
      await page.getByRole("button", { name: "Suggest steps" }).click();
      const suggested = page.getByLabel(/^Suggested step 1/);
      await suggested.waitFor();
      await suggested.fill("she stops first");
      await intentField("Camera").fill("pan left");

      await assistantDoes("set_intent", { after: a, before: b, description: "they leave", camera: "pan left" });
      await line("description").filter({ hasText: "The saved description changed while you were editing (now: they leave). Yours is kept and not applied." }).waitFor();
      assert.equal(await intentChanged().count(), 1, "the camera is saved as typed");
      assert.equal(await page.getByTestId("saved-description-changed").count(), 0, "one line for one change");
      assert.equal(await intentField("Description").inputValue(), "she turns. she smiles");
      assert.equal(await saveIntent().isDisabled(), true, "nothing goes over the saved one before the user chose");
      await page.getByTestId("workspace-timeline").click();
      await page.getByTestId("save-notice").filter({ hasText: "the intent (Save intent), the suggested steps (Add suggestion)" }).waitFor();

      await line("description").getByRole("button", { name: "Take the saved one" }).click();
      await line("description").waitFor({ state: "detached" });
      assert.equal(await intentField("Description").inputValue(), "they leave");
      assert.equal(await suggested.inputValue(), "she stops first", "an edited suggestion is not lost with it");
      assert.equal(await page.getByTestId("saved-description-changed").count(), 0, "and not asked about again");
      assert.equal(await saveIntent().isDisabled(), true, "nothing is left to save");

      // The user's own Add suggestion is a change of the steps like any other.
      await page.getByRole("button", { name: "Add suggestion" }).first().click();
      assert.equal(await intentChanged().count(), 0);
      await assistantDoes("set_intent", { after: a, before: b, description: "they leave", camera: "pan left", steps: [{ text: "rain", at: 0.2 }] });
      await line("steps").filter({ hasText: "(now: rain (20%))" }).waitFor();
      assert.equal(await intentField("Step 1").inputValue(), "she stops first");
      await line("steps").getByRole("button", { name: "Keep mine" }).click();
      await line("steps").waitFor({ state: "detached" });
      assert.deepEqual((await savedIntent(a, b)).steps, ["rain"], "keeping it saves nothing yet");
      await pressSaveIntent();
      assert.deepEqual(await savedIntent(a, b), { description: "they leave", camera: "pan left", steps: ["she stops first"] });
      assert.equal(await intentChanged().count(), 0);
    });

    test("Generate uses the intent on screen but writes no field that still waits for the user's choice", LIMIT, async () => {
      const [a, b] = await withAssistant(4);
      await intentField("Description").fill("she runs");
      await assistantDoes("set_intent", { after: a, before: b, description: "they leave" });
      await intentChanged().waitFor();
      await intentField("Camera").fill("pan left");
      const submitted = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname === "/jobs" &&
        (request.postDataJSON() as { pluginId: string }).pluginId.startsWith("generate."));
      await page.getByTestId("generate-btn").click();
      const { input } = (await submitted).postDataJSON() as { input: { intent: { description: string; camera: string } } };
      assert.deepEqual([input.intent.description, input.intent.camera], ["she runs", "pan left"]);
      assert.deepEqual(await savedIntent(a, b), { description: "they leave", camera: "pan left", steps: [] });
      assert.equal(await intentField("Description").inputValue(), "she runs");
      assert.equal(await intentChanged().count(), 1);
    });

    test("the user's own save asks nothing, also when its event comes before its answer", LIMIT, async () => {
      const [a, b] = await withAssistant(4);
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/intent", async (route) => {
        const response = await fetchRoute(route);
        await gate;
        await route.fulfill({ response });
      });
      try {
        await intentField("Description").fill("rain");
        const asked = page.waitForRequest("**/gaps/*/*/intent");
        const readAgain = page.waitForResponse((response) => response.request().method() === "GET" && new URL(response.url()).pathname === "/project");
        await saveIntent().click();
        await asked;
        await intentField("Description").fill("rain and wind");
        await readAgain;
        await page.waitForTimeout(300); // time to draw a line that must not come
        assert.equal(await intentChanged().count(), 0);
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.locator("[data-testid=intent-card] button:enabled").filter({ hasText: "Save intent" }).waitFor();
      assert.equal(await intentField("Description").inputValue(), "rain and wind");
      assert.equal(await intentChanged().count(), 0);
      await pressSaveIntent();
      assert.equal((await savedIntent(a, b)).description, "rain and wind");
    });

    test("an intent saved elsewhere just before the page's save reaches the core is not overwritten", LIMIT, async () => {
      await newProject(4);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const [a, b] = await cutOrder(env) as [string, string, ...string[]];
      /** Presses Save intent; another client saves `description` after the page made its request and before the core gets that. */
      const saveAfter = async (description: string) => {
        let first = true;
        let release!: () => void;
        const gate = new Promise<void>((resolve) => (release = resolve));
        await page.route("**/gaps/*/*/intent", async (route) => {
          if (first) {
            first = false;
            await gate;
          }
          await route.continue();
        });
        try {
          const asked = page.waitForRequest("**/gaps/*/*/intent");
          await saveIntent().click();
          await asked;
          await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
            params: { path: { after: a, before: b } }, body: { intent: { description, camera: (await savedIntent(a, b)).camera ?? "" }, keyIds: [] },
          }));
        } finally {
          await unrouteAndWait(page, release);
        }
      };

      await intentField("Camera").fill("pan left");
      await saveAfter("they leave");
      await until("the camera is saved", async () => (await savedIntent(a, b)).camera === "pan left" || undefined);
      assert.equal((await savedIntent(a, b)).description, "they leave", "only the camera was written");
      await shows("Description", "they leave");
      assert.equal(await intentChanged().count(), 0);

      // Both fields go out in one save, which the core refuses; the camera has no question and is then saved by itself.
      await intentField("Description").fill("she runs");
      await intentField("Camera").fill("tilt up");
      await saveAfter("they run");
      await intentChanged().filter({ hasText: "The saved description changed while you were editing (now: they run)." }).waitFor();
      assert.equal(await intentField("Description").inputValue(), "she runs");
      await until("the camera is saved without the description", async () => (await savedIntent(a, b)).camera === "tilt up" || undefined);
      assert.equal((await savedIntent(a, b)).description, "they run", "nothing goes over it before the user chose");
      assert.equal(await intentChanged().count(), 1, "the question is still open");
      await intentChanged().getByRole("button", { name: "Keep mine" }).click();
      await pressSaveIntent();
      assert.deepEqual(await savedIntent(a, b), { description: "she runs", camera: "tilt up", steps: [] });
    });

    test("what is typed on after Save intent keeps the space or line break before it", LIMIT, async () => {
      const [a, b] = await withAssistant(4);
      /** Goes on typing at the end of the field, as after a click there. */
      const typeOn = async (label: string, text: string) => {
        await intentField(label).focus();
        await page.keyboard.press("Control+End");
        await page.keyboard.type(text);
      };
      await intentField("Description").fill("rain and ");
      await page.getByTestId("intent-card").getByPlaceholder("One item per line").first().fill("hat\n");
      await pressSaveIntent();
      assert.equal((await savedIntent(a, b)).description, "rain and", "what is saved is trimmed");
      assert.equal(await intentField("Description").inputValue(), "rain and ");
      assert.equal(await saveIntent().isDisabled(), true, "the space is no change");
      await typeOn("Description", "wind");
      assert.equal(await intentField("Description").inputValue(), "rain and wind");
      const keep = page.getByTestId("intent-card").getByPlaceholder("One item per line").first();
      await keep.focus();
      await page.keyboard.press("Control+End");
      await page.keyboard.type("coat");
      assert.equal(await keep.inputValue(), "hat\ncoat");
      await intentField("Description").fill("rain and wind ");
      await pressSaveIntent();
      await page.getByTestId("workspace-timeline").click();
      await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor({ timeout: 5_000 });
      assert.equal(await page.getByTestId("save-notice").count(), 0);
      await page.getByTestId("workspace-fill").click();
      await shows("Description", "rain and wind");
    });

    /** The texts of the suggested steps on screen, in their order. */
    const suggestedTexts = () => page.getByLabel(/^Suggested step/).evaluateAll((all) => all.map((one) => (one as HTMLInputElement).value));

    test("steps suggested for an earlier description do not replace an edited suggestion", LIMIT, async () => {
      const [a, b] = await withAssistant(4);
      await intentField("Description").fill("she turns. she smiles");
      await pressSaveIntent();
      const suggest = page.getByRole("button", { name: "Suggest steps" });
      const first = page.getByLabel(/^Suggested step 1/);
      await suggest.click();
      await first.waitFor();
      await first.fill("she stops first");

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/jobs", async (route) => {
        if (route.request().method() === "POST") await gate;
        await route.continue();
      });
      const answered = page.waitForEvent("console", { predicate: (message) => message.text().includes("step(s) suggested"), timeout: 30_000 });
      answered.catch(() => undefined); // a failure before it is awaited says enough
      try {
        const asked = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname === "/jobs");
        await suggest.click();
        await asked;
        await assistantDoes("set_intent", { after: a, before: b, description: "they leave" });
        await page.getByTestId("saved-description-changed").waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
      await answered;
      // With the old description back the card shows again whether the plugin still works: Suggest steps comes back only
      // once the answer has been handled.
      await assistantDoes("set_intent", { after: a, before: b, description: "she turns. she smiles" });
      await page.getByTestId("saved-description-changed").waitFor({ state: "detached" });
      await page.locator("[data-testid=intent-card] button:enabled").filter({ hasText: "Suggest steps" }).waitFor();
      assert.deepEqual(await suggestedTexts(), ["she stops first", "she smiles"]);
    });

    test("Suggest steps pressed again keeps edited suggestions, also one being typed in, and adds the new ones", LIMIT, async () => {
      await withAssistant(4);
      await intentField("Description").fill("she turns. she smiles");
      const suggest = page.getByRole("button", { name: "Suggest steps" });
      const second = page.getByLabel(/^Suggested step 2/);
      await suggest.click();
      await second.waitFor();

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/jobs", async (route) => {
        if (route.request().method() === "POST") await gate;
        await route.continue();
      });
      try {
        const asked = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname === "/jobs");
        await suggest.click();
        await asked;
        await second.fill("she stops"); // typed while the answer is on its way
        await page.keyboard.press("ArrowLeft");
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.getByLabel(/^Suggested step 3/).waitFor();
      await page.keyboard.type("!"); // the caret is where it was
      assert.deepEqual(await suggestedTexts(), ["she stop!s", "she turns", "she smiles"]);
    });

    test("an intent and a suggestion are named when another client leaves one cut only", LIMIT, async () => {
      await newProject(3);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const [a, b, c] = (await cutOrder(env)) as [string, string, string];
      await intentField("Description").fill("she turns. she smiles");
      await page.getByRole("button", { name: "Suggest steps" }).click();
      const first = page.getByLabel(/^Suggested step 1/);
      await first.waitFor();
      await first.fill("she stops first");
      await call(env.client.api.POST("/cuts/delete", { body: { ids: [b, c] } }));
      await page.getByTestId("fill-empty").waitFor();
      const line = dropped().filter({ hasText: `The cuts changed and the gap ${a}→${b} is gone.` });
      await line.filter({ hasText: "the intent she turns. she smiles" }).filter({ hasText: "a suggested step she stops first" }).waitFor();
      assert.equal((await dropped().innerText()).split("she stops first").length, 2, "named once");
    });

    test("a typed key offset is named once with its text when its key goes away while its gap stays", LIMIT, async () => {
      const [a, b] = await withAssistant(5, seedKeys);
      const [key, other] = (await project()).keys;
      await page.locator("[data-testid=key-offset-input]:enabled").waitFor();
      await page.locator(`[data-testid=key-marker][data-key="${key!.id}"]`).focus();
      await page.getByTestId("key-offset-input").fill("5");

      // Simulate the key disappearing from the project while its gap stays, triggered by a real assistant change.
      let hideKey = true;
      await page.route("**/project", async (route) => {
        if (!hideKey || route.request().method() !== "GET") return route.continue();
        const response = await fetchRoute(route);
        const body = await response.json() as { project: { keys: { id: string }[] } };
        body.project.keys = body.project.keys.filter((item) => item.id !== key!.id);
        await route.fulfill({ response, json: body });
      });
      try {
        await assistantDoes("set_key_time", { key_id: other!.id, time_frames: 4 });
        await page.locator(`[data-testid=key-marker][data-key="${key!.id}"]`).waitFor({ state: "detached" });
        await shownGap(`${a}->${b}`);
        await dropped()
          .filter({ hasText: `A key of the gap ${a}→${b} is gone. Not applied, so dropped: the offset of key ${key!.id} 5.` })
          .waitFor();
        // Told once: nothing is left that stops leaving.
        await page.getByTestId("workspace-timeline").click();
        await page.locator("[data-testid=workspace-timeline][aria-pressed=true]").waitFor();
        assert.equal(await page.getByTestId("save-notice").count(), 0);
      } finally {
        hideKey = false;
        await unrouteAndWait(page);
      }
    });

    test("text typed in Fill stays while the project cannot be read, but not for another project", LIMIT, async () => {
      await newProject(3);
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      const [a, b] = await cutOrder(env) as [string, string, string];
      const failed = page.getByTestId("project-read-error");
      const saveElsewhere = (description: string) => call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
        params: { path: { after: a, before: b } }, body: { intent: { description }, keyIds: [] },
      }));
      const failReads = () => page.route((url) => url.pathname === "/project", (route) =>
        route.request().method() === "GET" ? route.abort() : route.continue());
      await intentField("Description").fill("she runs");
      await failReads();
      try {
        await saveElsewhere("they leave");
        await page.locator("[data-testid=project-read-error], main.workspace > p.error").waitFor();
        assert.equal(await intentField("Description").inputValue(), "she runs");
        await failed.waitFor();
        // The core refuses a save made from the old value, and the page cannot read the new one.
        await saveIntent().click();
        await page.getByText("The intent was not saved: it was changed elsewhere at the same time.").waitFor();
        assert.equal((await savedIntent(a, b)).description, "they leave");
        assert.equal(await intentField("Description").inputValue(), "she runs");
      } finally {
        await unrouteAndWait(page);
      }
      await page.getByTestId("project-read-again").click();
      await failed.waitFor({ state: "detached" });
      await intentChanged().filter({ hasText: "(now: they leave)" }).waitFor();
      assert.equal(await intentField("Description").inputValue(), "she runs");

      await failReads();
      try {
        await projectWithCuts(env, 2);
        await page.locator("main.workspace > p.error").waitFor();
        assert.equal(await failed.count(), 0);
        assert.equal(await page.getByTestId("intent-card").count(), 0, "nothing of the last project is left to type in");
      } finally {
        await unrouteAndWait(page);
      }
      await newProject(2); // the next change reads the project that is open
    });
  });
}
