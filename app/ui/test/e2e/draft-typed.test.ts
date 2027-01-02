// Text typed while Draft prompt is running, in Chromium and WebKit: the draft never replaces it, in its field or
// in the project, and is offered beside it. The prompt and the negative prompt are judged apart. What a draft does when
// nothing was typed is tested in fill.test.ts.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import { isDeepStrictEqual } from "node:util";
import type { Browser, Page, Route } from "playwright-core";
import { BROWSERS, type Env, browserNames, fetchRoute, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait } from "./harness.ts";

/** Each test has this long: one that waits for something that never comes fails instead of holding the run. */
const LIMIT = { timeout: 90_000 };
const MINE = "what the user typed";
const MINE_NOT = "what the user does not want";

for (const name of browserNames) {
  describe(`typed while drafting (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 3);
      browser = await BROWSERS[name]!.launch({ headless: true });
      page = await openUi(browser, env);
      page.setDefaultTimeout(15_000);
    });
    afterEach(saveOnFailure(() => page, `typed while drafting (${name})`));
    afterEach(async () => {
      // A test that failed in between leaves the queue paused.
      if (env) await call(env.client.api.POST("/jobs/resume"));
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const prompt = () => page.getByTestId("gap-prompt");
    const negative = () => page.getByTestId("gap-negative-prompt");
    const boxes = async () => ({ text: await prompt().inputValue(), negative: await negative().inputValue() });
    const showGap = async (gap: string) => {
      await page.locator(`[data-testid=gap-row][data-gap-key="${gap}"] [data-testid=gap-select]`).click();
      await page.locator(`[data-testid=gap-row][data-gap-key="${gap}"][data-active=true]`).waitFor();
    };
    const saved = async (): Promise<{ text: string; negative: string; by: string | null }> => {
      const { gaps } = (await call(env.client.api.GET("/project"))).project;
      const own = gaps.find((gap) => gap.after === "c001" && gap.before === "c002")?.prompt;
      return { text: own?.text ?? "", negative: own?.negative ?? "", by: own?.by ?? null };
    };
    const jobs = async () => (await call(env.client.api.GET("/jobs"))).jobs;
    /** Waits at most 10 s until `read` answers something. */
    const until = async <T,>(what: string, read: () => Promise<T | undefined>): Promise<T> => {
      const deadline = Date.now() + 10_000;
      for (;;) {
        const value = await read();
        if (value !== undefined) return value;
        if (Date.now() > deadline) throw new Error(`waited 10 s: ${what}`);
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
    };
    /** Waits until the project holds `expected`: a field is saved as it is left, and nothing on screen says when. */
    const savedAs = async (expected: Partial<Awaited<ReturnType<typeof saved>>>) => {
      let now = await saved();
      await until("the project holds the texts", async () => {
        now = await saved();
        return isDeepStrictEqual({ ...now, ...expected }, now) || undefined;
      }).catch(() => assert.deepEqual(now, { ...now, ...expected }));
    };

    /** Shows the prompt of a new project's first gap, with both texts saved before the draft. */
    const start = async () => {
      await projectWithCuts(env, 3);
      const { folder } = await call(env.client.api.GET("/project"));
      await page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor();
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      await page.getByTestId("fill-advanced-toggle").click();
      await page.getByTestId("prompt-plugin-select").selectOption("prompt.template");
      // The test before may have left an offer for the gap of the same name.
      assert.equal(await page.locator("[data-testid^=drafted-], [data-testid^=dismissed-]").count(), 0, "an offer does not move into another project");
      await prompt().fill("saved before");
      await negative().fill("not wanted before");
    };
    /** Presses Draft prompt while the core's queue is paused, so the job is under way until `finish`. */
    const draft = async () => {
      await call(env.client.api.POST("/jobs/pause"));
      await page.getByTestId("draft-prompt").click();
      await page.getByTestId("draft-prompt").filter({ hasText: "Drafting…" }).waitFor();
      const id = await until("the draft's job is queued", async () => (await jobs()).find((job) => job.state === "queued")?.id);
      /** Lets the job end and answers what it drafted, once the page is done with it. */
      return async () => {
        await call(env.client.api.POST("/jobs/resume"));
        const data = await until("the draft's job ended", async () => (await jobs()).find((job) => job.id === id && job.state === "succeeded")?.data);
        // Shown only beside the gap that is drafted; another gap shows the plain button at once.
        await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
        return { text: String(data.prompt), negative: String(data.negative_prompt) };
      };
    };

    /** The core takes each save of a prompt, and its answer waits for the function returned; with `lost` it never comes. */
    const hold = async (lost = false) => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        const response = await fetchRoute(route);
        await gate;
        await (lost ? route.abort() : route.fulfill({ response }));
      });
      return release;
    };

    // Filling the second field leaves the first, which saves it: each order has one text saved and one still in its box.
    for (const last of ["negative prompt", "prompt"] as const) {
      test(`both texts typed meanwhile stay, the ${last} still in its box; the draft is offered beside each`, LIMIT, async () => {
        await start();
        const finish = await draft();
        if (last === "prompt") {
          await negative().fill(MINE_NOT);
          await prompt().fill(MINE);
          await savedAs({ negative: MINE_NOT });
        } else {
          await prompt().fill(MINE);
          await negative().fill(MINE_NOT);
          await savedAs({ text: MINE });
        }
        const drafted = await finish();
        assert.deepEqual(await boxes(), { text: MINE, negative: MINE_NOT });
        await page.getByTestId("fill-advanced-toggle").focus(); // leaves the box, which saves it
        await savedAs({ text: MINE, negative: MINE_NOT, by: null });

        const offer = page.getByTestId("drafted-text");
        const offerNegative = page.getByTestId("drafted-negative");
        await offer.filter({ hasText: "Another text for this field:" }).waitFor();
        await offerNegative.waitFor();
        await offer.getByRole("button", { name: "Use this text" }).click();
        await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
        await savedAs({ text: drafted.text, negative: MINE_NOT });
        assert.match((await saved()).by ?? "", /^prompt\.template@/);
        assert.equal(await prompt().inputValue(), drafted.text);
        assert.equal(await negative().inputValue(), MINE_NOT, "one button puts one text in");
        await offerNegative.getByRole("button", { name: "Use this text" }).click();
        await offerNegative.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" }).waitFor();
        await savedAs({ text: drafted.text, negative: drafted.negative });
        assert.equal(await negative().inputValue(), drafted.negative);

        // Put back brings each text back alone and offers the draft again.
        await offer.getByRole("button", { name: "Put back" }).click();
        await offer.filter({ hasText: drafted.text }).getByRole("button", { name: "Use this text" }).waitFor();
        await savedAs({ text: MINE, negative: drafted.negative, by: null });
        assert.deepEqual(await boxes(), { text: MINE, negative: drafted.negative });
        await offerNegative.getByRole("button", { name: "Put back" }).click();
        await offerNegative.filter({ hasText: drafted.negative }).getByRole("button", { name: "Use this text" }).waitFor();
        await savedAs({ text: MINE, negative: MINE_NOT, by: null });

        // Dismiss ends the line of a draft and of a replaced text, and changes no text.
        await offerNegative.getByRole("button", { name: "Dismiss" }).click();
        await offerNegative.waitFor({ state: "detached" });
        await offer.getByRole("button", { name: "Use this text" }).click();
        await offer.getByRole("button", { name: "Put back" }).waitFor();
        await savedAs({ text: drafted.text, negative: MINE_NOT });

        // Another draft with nothing typed goes in, and keeps the line with the user's text.
        await page.getByTestId("draft-prompt").click();
        await savedAs({ text: drafted.text, negative: drafted.negative });
        await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
        await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
        await offer.getByRole("button", { name: "Dismiss" }).click();
        await offer.waitFor({ state: "detached" });
        assert.deepEqual(await boxes(), drafted);
        await savedAs(drafted);
      });
    }

    test("only the text that was typed is kept; the draft replaces the other one", LIMIT, async () => {
      await start();
      const finish = await draft();
      await negative().fill(MINE_NOT);
      const drafted = await finish();
      assert.equal(await prompt().inputValue(), drafted.text);
      assert.equal(await negative().inputValue(), MINE_NOT);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: drafted.text, negative: MINE_NOT });
      // The draft replaced the user's saved prompt, so Put back is offered for it; the negative prompt kept what was typed.
      await page.getByTestId("drafted-text").filter({ hasText: "saved before" }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await page.getByTestId("drafted-text").getByRole("button", { name: "Use this text" }).count(), 0);
      await page.getByTestId("drafted-negative").waitFor();
    });

    test("a text typed while the draft is being saved stays and is saved after it", LIMIT, async () => {
      await start();
      const finish = await draft();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        await gate;
        await route.continue();
      });
      try {
        const saving = page.waitForRequest("**/gaps/*/*/prompt");
        const finished = finish();
        finished.catch(() => undefined); // awaited below, unless a step before fails
        await saving;
        await prompt().fill(MINE);
        release();
        const drafted = await finished;
        assert.deepEqual(await boxes(), { text: MINE, negative: drafted.negative });
        await page.getByTestId("drafted-text").filter({ hasText: drafted.text }).waitFor();
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: MINE, negative: drafted.negative, by: null });
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("the replaced text can be put back when the answer to the save is late or lost", LIMIT, async () => {
      await start();
      const finish = await draft();
      await prompt().fill(MINE);
      const drafted = await finish();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE });
      const offer = page.getByTestId("drafted-text");
      const putBack = (text: string) => offer.filter({ hasText: text }).getByRole("button", { name: "Put back" });
      const edited = `${drafted.text} and more`;

      let release = await hold();
      try {
        await offer.getByRole("button", { name: "Use this text" }).click();
        await until("the draft is in its field before the answer", async () => (await prompt().inputValue()) === drafted.text || undefined);
        await prompt().press("Control+End");
        await prompt().pressSequentially(" and more");
        await unrouteAndWait(page, release);
        await putBack(MINE).waitFor();
        assert.equal(await prompt().inputValue(), edited);
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: edited });
        // The second click of a double click does nothing: Put back stands where Use this text was.
        await putBack(MINE).dispatchEvent("click", { detail: 2 });
        await putBack(MINE).click();
        await putBack(edited).waitFor();
        await savedAs({ text: MINE });

        release = await hold(true);
        await putBack(edited).click();
        await savedAs({ text: edited });
        await unrouteAndWait(page, release);
        await putBack(MINE).click();
        await savedAs({ text: MINE });
        await putBack(edited).waitFor(); // the line changes with the field, which can be later than the project
        assert.equal(await prompt().inputValue(), MINE);
        await putBack(edited).click();
        await savedAs({ text: edited });
        await putBack(MINE).waitFor(); // wait for the field to reflect the saved text
        assert.equal(await prompt().inputValue(), edited);
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("a refused save of one draft does not keep the other from being offered", LIMIT, async () => {
      await start();
      const finish = await draft();
      await prompt().fill(MINE);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, negative: "not wanted before" });
      try {
        // The core refuses the draft's negative prompt: it is no text.
        await page.route("**/gaps/*/*/prompt", async (route) => {
          await route.fulfill({ response: await fetchRoute(route, { postData: JSON.stringify({ negative: 1 }) }) });
        });
        const refused = page.waitForResponse((response) =>
          response.status() === 422 && response.request().method() === "PUT" && response.url().endsWith("/prompt"));
        refused.catch(() => undefined); // awaited below, unless a step before fails
        const drafted = await finish();
        assert.equal((await refused).status(), 422);
        await page.getByTestId("drafted-text").filter({ hasText: drafted.text }).getByRole("button", { name: "Use this text" }).waitFor();
        assert.deepEqual(await boxes(), { text: MINE, negative: "not wanted before" });
      } finally {
        await unrouteAndWait(page);
      }
    });

    test("a draft typed on before the answer to its save is not offered again", LIMIT, async () => {
      await start();
      const finish = await draft();
      await savedAs({ text: "saved before", negative: "not wanted before" });
      const release = await hold();
      try {
        const finished = finish();
        finished.catch(() => undefined); // awaited below, unless a step before fails
        const shown = await until("the draft is in its field before the answer", async () => {
          const value = await prompt().inputValue();
          return value === "saved before" ? undefined : value;
        });
        await prompt().press("Control+End");
        await prompt().pressSequentially(" and more");
        release();
        // The button is back once the page is done with the draft, and with what it offers.
        const drafted = await finished;
        assert.equal(shown, drafted.text);
        assert.equal(await page.getByTestId("draft-prompt").innerText(), "Draft prompt");
        // The draft itself is not offered again, while the user's text it replaced stays offered with Put back.
        assert.equal(await page.getByTestId("drafted-text").getByRole("button", { name: "Use this text" }).count(), 0);
        await page.getByTestId("drafted-text").filter({ hasText: "saved before" }).getByRole("button", { name: "Put back" }).waitFor();
        assert.deepEqual(await boxes(), { text: `${drafted.text} and more`, negative: drafted.negative });
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("texts saved with Save stay when the job ends while another gap is shown", LIMIT, async () => {
      await start();
      const finish = await draft();
      await prompt().fill(MINE);
      await negative().fill(MINE_NOT);
      await page.keyboard.press("Control+s");
      await savedAs({ text: MINE, negative: MINE_NOT });
      await showGap("c002->c003");
      const drafted = await finish();
      assert.equal(await prompt().inputValue(), "", "the other gap gets nothing");
      assert.equal(await page.getByTestId("drafted-text").count(), 0);
      await showGap("c001->c002");
      await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
      assert.equal(await prompt().inputValue(), MINE);
      assert.equal(await negative().inputValue(), MINE_NOT);
      await savedAs({ text: MINE, negative: MINE_NOT, by: null });
      await page.getByTestId("drafted-text").filter({ hasText: drafted.text }).waitFor();
    });

    /** Presses Use this text on the prompt's only line; its save waits for the function returned, so the line changes then. */
    const useDraftHeld = async () => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        await gate;
        await route.continue();
      });
      const saving = page.waitForRequest("**/gaps/*/*/prompt");
      saving.catch(() => undefined); // awaited below, unless the click fails
      await page.getByTestId("drafted-text").getByRole("button", { name: "Use this text" }).click();
      await saving;
      return release;
    };
    /** A typed prompt with a draft offered beside it. */
    const offeredBeside = async (mine: string) => {
      await start();
      const finish = await draft();
      await prompt().fill(mine);
      const drafted = await finish();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: mine });
      return drafted;
    };

    test("a press on Dismiss right after the draft changed into the user's text can be undone (point 14)", LIMIT, async () => {
      // Long enough for several rows of text, which the line with Undo keeps free.
      const mine = `${MINE} — ${"keep every word of the author's prompt ".repeat(3).trim()}`;
      await offeredBeside(mine);
      const offer = page.getByTestId("drafted-text");
      const dismissed = page.getByTestId("dismissed-text");
      const putBack = offer.filter({ hasText: mine }).getByRole("button", { name: "Put back" });
      const undo = dismissed.getByRole("button", { name: "Undo" });
      let release: (() => void) | undefined;
      try {
        release = await useDraftHeld();
        release();
        await putBack.waitFor();
        // The answer to the save shows this line above the prompt, which moves what is below.
        await page.getByTestId("prompt-meta").waitFor();
        // The pointer was on Use this text until now.
        const spot = await offer.getByRole("button", { name: "Dismiss" }).boundingBox();
        const line = await offer.boundingBox();
        assert.ok(spot && line);
        const [x, y] = [spot.x + spot.width / 2, spot.y + spot.height / 2];
        await page.mouse.click(x, y);
        await undo.waitFor();
        assert.equal((await dismissed.boundingBox())?.height, line.height, "the lines below stay where they are");
        // A second press at the same place hits nothing, also as a double click.
        await page.mouse.click(x, y);
        await page.waitForTimeout(100);
        assert.equal(await undo.count(), 1);
        await undo.click();
        await putBack.waitFor();
        await page.mouse.dblclick(x, y);
        await undo.waitFor();
        await page.waitForTimeout(100);
        assert.equal(await undo.count(), 1, "a double click does not bring the line back");
        await undo.click();
        await putBack.click();
        await offer.getByRole("button", { name: "Use this text" }).waitFor();
        await savedAs({ text: mine });
        assert.equal(await prompt().inputValue(), mine);

        // Undo is there until the gap is left.
        await offer.getByRole("button", { name: "Use this text" }).click();
        await putBack.waitFor();
        await offer.getByRole("button", { name: "Dismiss" }).click();
        await undo.waitFor();
        await showGap("c002->c003");
        await showGap("c001->c002");
        assert.equal(await dismissed.count(), 0);
        assert.equal(await offer.count(), 0);
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("the focus stays on Dismiss as its line changes, then goes to Undo and to Put back (point 16)", LIMIT, async () => {
      await offeredBeside(MINE);
      const offer = page.getByTestId("drafted-text");
      const dismissed = page.getByTestId("dismissed-text");
      const putBack = offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" });
      const focused = () => page.evaluate(() => document.activeElement?.textContent.trim());
      let release: (() => void) | undefined;
      try {
        release = await useDraftHeld();
        await offer.getByRole("button", { name: "Dismiss" }).focus();
        release();
        await putBack.waitFor();
        assert.equal(await focused(), "Dismiss");
        // Held Enter: its repeats do not press Undo.
        await page.keyboard.down("Enter");
        await dismissed.waitFor();
        for (let i = 0; i < 3; i++) await page.keyboard.down("Enter");
        await page.keyboard.up("Enter");
        assert.equal(await focused(), "Undo");
        // A new draft takes the first place: the focus stays on Undo, not on a button that is now Use this text.
        await page.getByTestId("prompt-plugin-select").selectOption("prompt.fake-template");
        const finish = await draft();
        await prompt().fill("typed on");
        await dismissed.getByRole("button", { name: "Undo" }).focus();
        await finish();
        await offer.getByRole("button", { name: "Use this text" }).waitFor();
        assert.equal(await focused(), "Undo");
        await page.keyboard.press("Space");
        await putBack.waitFor();
        assert.equal(await focused(), "Put back");
        await page.keyboard.press("Enter");
        await offer.filter({ hasText: "typed on" }).getByRole("button", { name: "Put back" }).waitFor();
        await savedAs({ text: MINE });
        assert.equal(await prompt().inputValue(), MINE);
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("keyboard focus stays on Use this text / Put back, moves to the next line's first button on Dismiss, or to Undo for a replaced text", LIMIT, async () => {
      await start();
      const finish = await draft();
      await prompt().fill(MINE);
      await negative().fill(MINE_NOT);
      const drafted = await finish();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, negative: MINE_NOT });
      const offer = page.getByTestId("drafted-text");
      const offerNegative = page.getByTestId("drafted-negative");
      const activeLabel = () => page.evaluate(() => document.activeElement?.textContent?.trim() ?? null);

      // Use this text -> Put back keeps focus on the primary button.
      await offer.getByRole("button", { name: "Use this text" }).focus();
      await page.keyboard.press("Enter");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await activeLabel(), "Put back", "focus stays on Put back after Use this text by keyboard");

      // Put back -> Use this text keeps focus on the primary button.
      await page.keyboard.press("Enter");
      await offer.filter({ hasText: drafted.text }).getByRole("button", { name: "Use this text" }).waitFor();
      assert.equal(await activeLabel(), "Use this text", "focus stays on Use this text after Put back by keyboard");
      await savedAs({ text: MINE });

      // Put both drafts in so MINE and MINE_NOT are kept as replaced lines, then run a second draft while typing in both so each field has two lines.
      await page.keyboard.press("Enter");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      await offerNegative.getByRole("button", { name: "Use this text" }).click();
      await offerNegative.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" }).waitFor();
      await savedAs({ text: drafted.text, negative: drafted.negative });
      await page.getByTestId("prompt-plugin-select").selectOption("prompt.fake-template");
      const finishSecond = await draft();
      await prompt().fill("edited for second draft");
      await negative().fill("edited negative for second draft");
      await finishSecond();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "edited for second draft", negative: "edited negative for second draft" });
      assert.equal(await offer.count(), 2, "two lines are shown for the prompt");
      assert.equal(await offerNegative.count(), 2, "two lines are shown for the negative prompt");

      // Dismissing the first of two lines moves focus to the first button of the line now in that row, not Dismiss.
      await offer.nth(0).getByRole("button", { name: "Dismiss" }).focus();
      await page.keyboard.press("Enter");
      await until("one prompt line left", async () => ((await offer.count()) === 1 ? true : undefined));
      assert.equal(await activeLabel(), "Put back", "focus moves to Put back of the remaining prompt line");

      // Dismissing a replaced text moves focus to Undo in its place, below the draft.
      await offerNegative.nth(1).getByRole("button", { name: "Dismiss" }).focus();
      await page.keyboard.press("Enter");
      await until("one negative line left", async () => ((await offerNegative.count()) === 1 ? true : undefined));
      assert.equal(await activeLabel(), "Undo");
      assert.equal(await page.getByTestId("dismissed-negative").count(), 1);

      // Dismissing a replaced text of the other field keeps that Undo: each brings its own text back.
      await offer.getByRole("button", { name: "Dismiss" }).focus();
      await page.keyboard.press("Enter");
      await page.getByTestId("dismissed-text").waitFor();
      assert.equal(await activeLabel(), "Undo");
      await page.getByTestId("dismissed-negative").getByRole("button", { name: "Undo" }).click();
      await offerNegative.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" }).waitFor();
      await page.getByTestId("dismissed-text").getByRole("button", { name: "Undo" }).click();
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await page.locator("[data-testid^=dismissed-]").count(), 0);
    });

    test("after a Put back whose save failed, a new draft leaves no line of the old draft (point 13)", LIMIT, async () => {
      await start();
      const finish = await draft();
      await prompt().fill(MINE);
      const drafted = await finish();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE });
      const offer = page.getByTestId("drafted-text");
      await offer.getByRole("button", { name: "Use this text" }).click();
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      await savedAs({ text: drafted.text });

      // Put back fails with 500 (not 4xx, so the pending use stayed open).
      await page.route("**/gaps/*/*/prompt", async (route) => {
        await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "boom" }) });
      });
      try {
        const failed = page.waitForResponse((res) => res.status() === 500 && res.url().endsWith("/prompt"));
        failed.catch(() => undefined);
        await offer.getByRole("button", { name: "Put back" }).click();
        assert.equal((await failed).status(), 500);
      } finally {
        await unrouteAndWait(page);
      }

      // Now a new draft runs and goes in: no old-draft line remains, and the user's text stays.
      await page.getByTestId("prompt-plugin-select").selectOption("prompt.fake-template");
      await page.getByTestId("draft-prompt").click();
      await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
      await until("the new draft is in the field", async () => (await prompt().inputValue()) !== drafted.text || undefined);
      assert.equal(await offer.count(), 1, "only the user's replaced text line remains");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.filter({ hasText: "Another text for this field:" }).count(), 0);
      // The second plugin replaced the first plugin's unchanged negative prompt, so only the user's original one is offered.
      const offerNegative = page.getByTestId("drafted-negative");
      assert.equal(await offerNegative.count(), 1);
      await offerNegative.filter({ hasText: "not wanted before" }).getByRole("button", { name: "Put back" }).waitFor();
    });

    test("Dismiss of the last line moves focus to the field it belongs to (point 10)", LIMIT, async () => {
      await start();
      const finish = await draft();
      await prompt().fill(MINE);
      await negative().fill(MINE_NOT);
      await finish();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, negative: MINE_NOT });

      const offer = page.getByTestId("drafted-text");
      const offerNegative = page.getByTestId("drafted-negative");
      await offer.waitFor();
      await offerNegative.waitFor();

      await offer.getByRole("button", { name: "Dismiss" }).focus();
      // Held Enter writes no line breaks into the prompt; the next real key press works at once.
      await page.keyboard.down("Enter");
      await offer.waitFor({ state: "detached" });
      for (let i = 0; i < 4; i++) await page.keyboard.down("Enter");
      assert.equal(
        await page.evaluate(() => document.activeElement?.getAttribute("data-testid")),
        "gap-prompt",
        "focus moves to the prompt field after Dismiss of its last line",
      );
      assert.equal(await prompt().inputValue(), MINE, "Enter did not type into the prompt field");
      await page.keyboard.up("Enter");
      await page.keyboard.type("!");
      assert.equal(await prompt().inputValue(), `${MINE}!`);

      await offerNegative.getByRole("button", { name: "Dismiss" }).focus();
      await page.keyboard.press("Space");
      await offerNegative.waitFor({ state: "detached" });
      assert.equal(
        await page.evaluate(() => document.activeElement?.getAttribute("data-testid")),
        "gap-negative-prompt",
        "focus moves to the negative prompt field after Dismiss of its last line",
      );
      assert.equal(await negative().inputValue(), MINE_NOT, "Space did not type into the negative prompt field");
    });

    test("a draft that replaces the user's own prompt after dismissing an earlier offer still offers Put back", LIMIT, async () => {
      await start();
      const finish = await draft();
      await prompt().fill(MINE);
      await negative().fill(MINE_NOT);
      const firstDraft = await finish();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, negative: MINE_NOT, by: null });

      const offer = page.getByTestId("drafted-text");
      const offerNegative = page.getByTestId("drafted-negative");
      await offer.filter({ hasText: firstDraft.text }).getByRole("button", { name: "Dismiss" }).click();
      await offer.waitFor({ state: "detached" });
      await offerNegative.filter({ hasText: firstDraft.negative }).getByRole("button", { name: "Dismiss" }).click();
      await offerNegative.waitFor({ state: "detached" });

      // Nothing typed since this job starts: the new draft replaces both fields and offers Put back for each.
      await page.getByTestId("draft-prompt").click();
      await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
      await savedAs({ text: firstDraft.text, negative: firstDraft.negative });
      assert.deepEqual(await boxes(), firstDraft);

      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      await offerNegative.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" }).waitFor();

      await offer.getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await offerNegative.getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, negative: MINE_NOT, by: null });
      await offer.getByRole("button", { name: "Use this text" }).waitFor();
      await offerNegative.getByRole("button", { name: "Use this text" }).waitFor();
      assert.deepEqual(await boxes(), { text: MINE, negative: MINE_NOT });
    });

    // Point 21: the assistant's draft_gap_prompt ends with this one request, so no agent is needed here.
    const ASSISTANT = { text: "drafted by the assistant", negative: "not wanted by the assistant", by: "prompt.template@1.0.0" };
    const draftFromOutside = (texts: { text?: string; negative?: string; by: string | null } = ASSISTANT) =>
      call(env.client.api.PUT("/gaps/{after}/{before}/prompt", { params: { path: { after: "c001", before: "c002" } }, body: texts }));
    /** Shows Fill again with the gap of the draft and its prompt fields: Fill opens with Advanced closed. */
    const backToGap = async () => {
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
      await showGap("c001->c002");
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
    };

    test("a draft the assistant saves offers the user's texts with Put back, also when Fill was not on screen (point 21)", LIMIT, async () => {
      await start();
      await prompt().fill(MINE);
      await negative().fill(MINE_NOT);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, negative: MINE_NOT, by: null });
      const offer = page.getByTestId("drafted-text");
      const offerNegative = page.getByTestId("drafted-negative");

      // The gap is on screen.
      await draftFromOutside();
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      await offerNegative.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" }).waitFor();
      assert.deepEqual(await boxes(), { text: ASSISTANT.text, negative: ASSISTANT.negative });
      await offer.getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await offerNegative.getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, negative: MINE_NOT, by: null });
      await offer.getByRole("button", { name: "Use this text" }).waitFor();
      await offerNegative.getByRole("button", { name: "Use this text" }).waitFor();
      assert.deepEqual(await boxes(), { text: MINE, negative: MINE_NOT });

      // Another workspace is on screen.
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("fill-workspace").waitFor({ state: "detached" });
      await draftFromOutside({ ...ASSISTANT, text: "drafted again" });
      await backToGap();
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      await offerNegative.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" }).waitFor();
      assert.deepEqual([await offer.count(), await offerNegative.count()], [1, 1], "each text is offered once");
      assert.deepEqual(await boxes(), { text: "drafted again", negative: ASSISTANT.negative });

      // Another gap is on screen, which gets no offer.
      await offer.getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await showGap("c002->c003");
      await draftFromOutside({ text: "drafted a third time", by: ASSISTANT.by });
      assert.equal(await offer.count(), 0);
      await showGap("c001->c002");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await prompt().inputValue(), "drafted a third time");
    });

    test("a prompt written from outside, as set_gap_prompt does, or emptied there offers the user's text (point 21)", LIMIT, async () => {
      await start();
      await prompt().fill(MINE);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, by: null });
      const offer = page.getByTestId("drafted-text");
      const box = (value: string) => until(`the box holds "${value}"`, async () => (await prompt().inputValue()) === value || undefined);

      // Twice in a row: only the user's text is offered, not the one the first call wrote.
      await draftFromOutside({ text: "written by the assistant", by: null });
      await box("written by the assistant");
      await draftFromOutside({ text: "written again", by: null });
      await box("written again");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1);
      assert.equal(await page.getByTestId("drafted-negative").count(), 0, "the negative prompt was not written");
      await offer.getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await offer.filter({ hasText: "Another text for this field:" }).getByRole("button", { name: "Use this text" }).waitFor();

      await draftFromOutside({ text: "", by: null });
      await box("");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await offer.waitFor({ state: "detached" });
      assert.equal(await prompt().inputValue(), MINE);
    });

    test("when Fill's draft save is refused while the assistant writes to the same gap, both user texts stay offered (point 22)", LIMIT, async () => {
      await start();
      await prompt().fill(MINE);
      await negative().fill(MINE_NOT);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, negative: MINE_NOT, by: null });
      const finish = await draft();
      const offer = page.getByTestId("drafted-text");
      const offerNegative = page.getByTestId("drafted-negative");

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      let arrived!: () => void;
      const fillPut = new Promise<void>((resolve) => (arrived = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        arrived();
        await gate;
        await route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ detail: "refused" }) });
      });
      try {
        const refused = page.waitForResponse((res) =>
          res.status() === 422 && res.request().method() === "PUT" && res.url().endsWith("/prompt"));
        refused.catch(() => undefined);
        const finished = finish();
        finished.catch(() => undefined);
        await fillPut;
        // While Fill's draft save is held, the assistant writes to the same gap.
        await draftFromOutside(ASSISTANT);
        await until("the assistant's texts are in both boxes", async () =>
          ((await prompt().inputValue()) === ASSISTANT.text && (await negative().inputValue()) === ASSISTANT.negative) || undefined);
        release();
        assert.equal((await refused).status(), 422);
        await finished;
      } finally {
        await unrouteAndWait(page, release);
      }

      assert.deepEqual(await boxes(), { text: ASSISTANT.text, negative: ASSISTANT.negative });
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      await offerNegative.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" }).waitFor();
      assert.deepEqual([await offer.count(), await offerNegative.count()], [1, 1]);

      // Put back of the user's text offers the assistant's text as another text, not as the user's.
      await offer.getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await until("MINE is back in the box", async () => (await prompt().inputValue()) === MINE || undefined);
      await offer.filter({ hasText: "Another text for this field:" }).filter({ hasText: ASSISTANT.text }).getByRole("button", { name: "Use this text" }).waitFor();
      assert.equal(await offer.getByRole("button", { name: "Put back" }).count(), 0);

      // A second write from outside replaces the assistant's text without offering it.
      await draftFromOutside({ text: "written again by the assistant", by: null });
      await until("the second assistant text is shown", async () => (await prompt().inputValue()) === "written again by the assistant" || undefined);
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1);
    });

    /** Holds a prompt PUT whose JSON body has `text === targetText`; other PUTs pass straight through. */
    const holdPutText = async (targetText: string, mode: "continue" | "refuse" | "abort" = "continue") => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      let hit!: () => void;
      const arrived = new Promise<void>((resolve) => (hit = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        const body = route.request().postDataJSON() as { text?: string } | null;
        if (body?.text !== targetText) {
          await route.continue();
          return;
        }
        if (mode === "abort") {
          const response = await fetchRoute(route);
          hit();
          await gate;
          await route.abort();
          void response;
          return;
        }
        hit();
        await gate;
        if (mode === "refuse") {
          await route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ detail: "refused" }) });
        } else {
          await route.continue();
        }
      });
      return { arrived, release };
    };

    test("Put back wins over a duplicate queued save of a newer typed text and offers the typed text once (point 26)", LIMIT, async () => {
      await start();
      await prompt().fill(MINE);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, by: null });
      const finish = await draft();
      await finish();
      const offer = page.getByTestId("drafted-text");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();

      // 1. Ctrl+S while Put back is held (and the first blur save already reached the core).
      await prompt().fill("newer for ctrl-s");
      let held = await holdPutText(MINE);
      try {
        await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).click();
        await savedAs({ text: "newer for ctrl-s", by: null });
        await held.arrived;
        await page.keyboard.press("Control+s");
        held.release();
      } finally {
        await unrouteAndWait(page, held.release);
      }
      await savedAs({ text: MINE, by: null });
      await until("MINE is in the box", async () => (await prompt().inputValue()) === MINE || undefined);
      await offer.filter({ hasText: "newer for ctrl-s" }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1, "newer typed text is offered once after Ctrl+S");

      // 2. Leaving the gap while Put back is held.
      await prompt().fill("newer for gap");
      held = await holdPutText("newer for ctrl-s");
      try {
        await offer.filter({ hasText: "newer for ctrl-s" }).getByRole("button", { name: "Put back" }).click();
        await savedAs({ text: "newer for gap", by: null });
        await held.arrived;
        const switchGap = showGap("c002->c003");
        switchGap.catch(() => undefined);
        held.release();
        await switchGap;
      } finally {
        await unrouteAndWait(page, held.release);
      }
      await showGap("c001->c002");
      await savedAs({ text: "newer for ctrl-s", by: null });
      await until("put back text is in the box after returning to gap", async () => (await prompt().inputValue()) === "newer for ctrl-s" || undefined);
      await offer.filter({ hasText: "newer for gap" }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1, "newer typed text is offered once after leaving the gap");

      // 3. Leaving the workspace while Put back is held.
      await prompt().fill("newer for workspace");
      held = await holdPutText("newer for gap");
      try {
        await offer.filter({ hasText: "newer for gap" }).getByRole("button", { name: "Put back" }).click();
        await savedAs({ text: "newer for workspace", by: null });
        await held.arrived;
        await page.getByTestId("workspace-arrange").click();
        held.release();
        await page.getByTestId("fill-workspace").waitFor({ state: "detached" });
      } finally {
        await unrouteAndWait(page, held.release);
      }
      await backToGap();
      await savedAs({ text: "newer for gap", by: null });
      await until("put back text is in the box after returning to Fill", async () => (await prompt().inputValue()) === "newer for gap" || undefined);
      await offer.filter({ hasText: "newer for workspace" }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1, "newer typed text is offered once after leaving Fill");

      // 4. Generate while Put back is held: Put back stays saved, typed text is offered once, and Generate uses what the box showed.
      await prompt().fill("newer for generate");
      held = await holdPutText("newer for workspace");
      const genReq = page.waitForRequest((req) => {
        if (req.method() !== "POST" || !req.url().endsWith("/jobs")) return false;
        const body = req.postDataJSON() as { pluginId?: string } | null;
        return Boolean(body?.pluginId?.startsWith("generate."));
      });
      genReq.catch(() => undefined);
      let genBody: { input?: { prompt?: string } };
      try {
        await offer.filter({ hasText: "newer for workspace" }).getByRole("button", { name: "Put back" }).click();
        await savedAs({ text: "newer for generate", by: null });
        await held.arrived;
        await page.getByTestId("generate-btn").click();
        held.release();
        // Await the generate request before unrouteAndWait toggles Playwright network interception.
        genBody = (await genReq).postDataJSON() as { input?: { prompt?: string } };
      } finally {
        await unrouteAndWait(page, held.release);
      }
      await savedAs({ text: "newer for workspace", by: null });
      await until("put back text is in the box", async () => (await prompt().inputValue()) === "newer for workspace" || undefined);
      await offer.filter({ hasText: "newer for generate" }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1, "newer typed text is offered once after Generate");
      assert.equal(genBody.input?.prompt, "newer for generate");
    });

    test("typing during Put back, or a refused or lost Put back, never loses either text (point 26)", LIMIT, async () => {
      await start();
      await prompt().fill(MINE);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE, by: null });
      const finish = await draft();
      await finish();
      const offer = page.getByTestId("drafted-text");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();

      // 1. Typing again while Put back is on its way: the newly typed text stays and is saved, and Put back stays offered.
      await prompt().fill("newer before");
      let held = await holdPutText(MINE);
      try {
        await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).click();
        await held.arrived;
        await prompt().fill("typed during put back");
        held.release();
      } finally {
        await unrouteAndWait(page, held.release);
      }
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "typed during put back", by: null });
      assert.equal(await prompt().inputValue(), "typed during put back");
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();

      // 2. Put back is refused (422) while Ctrl+S queues behind it: typed text stays saved and MINE stays offered.
      await prompt().fill("newer refused");
      held = await holdPutText(MINE, "refuse");
      try {
        const refused = page.waitForResponse((res) =>
          res.status() === 422 && res.request().method() === "PUT" && res.url().endsWith("/prompt"));
        refused.catch(() => undefined);
        await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).click();
        await savedAs({ text: "newer refused", by: null });
        await held.arrived;
        const queuedSave = page.waitForResponse((res) =>
          res.status() === 200 && res.request().method() === "PUT" && res.url().endsWith("/prompt"));
        queuedSave.catch(() => undefined);
        await page.keyboard.press("Control+s");
        held.release();
        assert.equal((await refused).status(), 422);
        // Wait for the queued save and the Save notice before unrouting or sending the next Ctrl+S.
        assert.equal((await queuedSave).status(), 200);
        await page.getByTestId("save-notice").waitFor();
      } finally {
        await unrouteAndWait(page, held.release);
      }
      await savedAs({ text: "newer refused", by: null });
      await until("refused typed text stays in box", async () => (await prompt().inputValue()) === "newer refused" || undefined);
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
    });

    /**
     * The core takes each save of a prompt, but its answer never comes. `versionFirst`: it is dropped by `drop` only
     * after the page has read the project with the save in it; else the page reads no project until `drop` is over.
     * With `first`, the core gets the save only once that is done. The page's log says which of the two it learned first.
     */
    const loseAnswers = async (versionFirst: boolean, first?: Promise<unknown>) => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      let taken!: () => void;
      const arrived = new Promise<void>((resolve) => (taken = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        await first;
        await fetchRoute(route);
        taken();
        if (versionFirst) await gate;
        await route.abort();
      });
      if (!versionFirst) {
        await page.route("**/project", async (route) => {
          await gate;
          await route.continue();
        });
      }
      const failed = page.waitForEvent("requestfailed", (request) => request.method() === "PUT" && request.url().endsWith("/prompt"));
      failed.catch(() => undefined); // awaited below, unless a step before fails
      const said = `fill: a prompt save without an answer is in the project${versionFirst ? "" : " after all"}`;
      const settled = page.waitForEvent("console", (message) => message.text() === said);
      settled.catch(() => undefined); // awaited below, unless a step before fails
      return {
        release,
        /** `seen` waits for what the page shows only once it has read the project with the save in it, not while it saves. */
        drop: async (seen: () => Promise<unknown>) => {
          await arrived;
          if (versionFirst) await seen();
          else await failed;
          await unrouteAndWait(page, release);
          await failed;
          await settled;
          await seen();
        },
      };
    };
    const boxHolds = (value: string) => until(`the box holds "${value}"`, async () => (await prompt().inputValue()) === value || undefined);

    for (const versionFirst of [true, false]) {
      const order = versionFirst ? "after the page has read the project" : "before the page reads the project";
      test(`a press whose answer is lost ${order} stays Put back, twice in a row, without what the draft said (#89)`, LIMIT, async () => {
        await offeredBeside(MINE);
        const offer = page.getByTestId("drafted-text");
        const putBack = (text: string) => offer.filter({ hasText: text }).getByRole("button", { name: "Put back" });
        await offer.getByRole("button", { name: "Use this text" }).click();
        await putBack(MINE).waitFor();
        await page.getByTestId("prompt-meta").waitFor();
        await prompt().fill("edited draft");
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: "edited draft", by: null });
        for (const [text, replaced] of [[MINE, "edited draft"], ["edited draft", MINE], [MINE, "edited draft"]] as const) {
          const lost = await loseAnswers(versionFirst);
          try {
            await putBack(text).click();
            await lost.drop(() => boxHolds(text));
          } finally {
            await unrouteAndWait(page, lost.release);
          }
          await putBack(replaced).waitFor();
          assert.equal(await offer.count(), 1);
          // The edited draft brings back what the draft said; the user's own text has nothing of it.
          await page.getByTestId("prompt-meta").waitFor({ state: text === MINE ? "detached" : "visible" });
          await page.getByTestId("inspector-error").waitFor({ state: "detached" });
        }
        await savedAs({ text: MINE, by: null });
      });

      for (const typed of [undefined, "typed while it was saved"]) {
        test(`a draft whose answer is lost ${order} ends the older one${typed ? ", beside an unsaved text" : ""} (#89)`, LIMIT, async () => {
          const old = await offeredBeside(MINE);
          const offer = page.getByTestId("drafted-text");
          await offer.filter({ hasText: old.text }).getByRole("button", { name: "Use this text" }).waitFor();
          await page.getByTestId("prompt-plugin-select").selectOption("prompt.fake-template");
          const finish = await draft();
          let typedOn!: () => void;
          const lost = await loseAnswers(versionFirst, new Promise<void>((resolve) => (typedOn = resolve)));
          let drafted: Awaited<ReturnType<typeof finish>>;
          try {
            const taken = page.waitForRequest("**/gaps/*/*/prompt");
            const finished = finish();
            finished.catch(() => undefined); // awaited below, unless a step before fails
            await taken;
            if (typed) await prompt().fill(typed);
            typedOn();
            await lost.drop(async () => {
              const text = await until("the draft is in the project", async () => {
                const now = await saved();
                return now.text !== MINE ? now.text : undefined;
              });
              if (!typed) return boxHolds(text);
              // The draft can be offered before; its negative prompt goes into the other field only with the project.
              const { negative: drafted } = await saved();
              assert.notEqual(drafted, old.negative);
              await until("the draft's negative prompt is in its field", async () => (await negative().inputValue()) === drafted || undefined);
            });
            drafted = await finished;
          } finally {
            typedOn();
            await unrouteAndWait(page, lost.release);
          }
          // Typed over the user's own text: that one is not brought back, as without a draft.
          const line = typed ? { text: drafted.text, button: "Use this text" } : { text: MINE, button: "Put back" };
          await offer.filter({ hasText: line.text }).getByRole("button", { name: line.button }).waitFor();
          assert.equal(await offer.count(), 1, "the older draft is gone");
          assert.equal(await prompt().inputValue(), typed ?? drafted.text);
          if (!typed) return;
          await page.getByTestId("fill-advanced-toggle").focus();
          await savedAs({ text: typed, by: null });
          await offer.filter({ hasText: drafted.text }).getByRole("button", { name: "Use this text" }).click();
          await offer.filter({ hasText: typed }).getByRole("button", { name: "Put back" }).waitFor();
          await savedAs({ text: drafted.text });
        });
      }

      test(`a lost Put back with Ctrl+S queued behind it, its answer lost ${order}, keeps both texts (point 26)`, LIMIT, async () => {
        await offeredBeside(MINE);
        const offer = page.getByTestId("drafted-text");
        const putBack = (text: string) => offer.filter({ hasText: text }).getByRole("button", { name: "Put back" });
        await offer.getByRole("button", { name: "Use this text" }).click();
        await putBack(MINE).waitFor();
        await prompt().fill("newer lost");
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: "newer lost", by: null });
        await prompt().fill("newer lost again");
        const held = await holdPutText(MINE, "abort");
        let showProject: (() => void) | undefined;
        try {
          if (!versionFirst) {
            const gate = new Promise<void>((resolve) => (showProject = resolve));
            await page.route("**/project", async (route) => {
              await gate;
              await route.continue();
            });
          }
          await putBack(MINE).click();
          await held.arrived;
          if (versionFirst) {
            // The page knows that Put back is in: the queued save of the text before it is skipped, as after an answer.
            await boxHolds(MINE);
            await page.keyboard.press("Control+s");
            held.release();
          } else {
            const queued = page.waitForResponse((res) => res.status() === 200 && res.request().method() === "PUT" && res.url().endsWith("/prompt"));
            queued.catch(() => undefined); // awaited below, unless a step before fails
            await page.keyboard.press("Control+s");
            held.release();
            assert.equal((await queued).status(), 200);
          }
        } finally {
          await unrouteAndWait(page, () => {
            held.release();
            showProject?.();
          });
        }
        const [text, other] = versionFirst ? [MINE, "newer lost again"] : ["newer lost again", MINE];
        await savedAs({ text, by: null });
        await boxHolds(text);
        await putBack(other).waitFor();
      });

      test(`a typed text whose answer is lost ${order} is saved, and what is typed on offers nothing (#84)`, LIMIT, async () => {
        await start();
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: "saved before", negative: "not wanted before" });
        const lost = await loseAnswers(versionFirst);
        try {
          await prompt().fill(MINE);
          await page.getByTestId("fill-advanced-toggle").focus();
          await lost.drop(async () => {
            // Save prompt is disabled while it saves too. A negative prompt written after the save shows that the page has
            // read a project with both.
            await draftFromOutside({ negative: "written after the save", by: null });
            await until("the page has read it", async () => (await negative().inputValue()) === "written after the save" || undefined);
          });
          await page.getByTestId("save-prompt").and(page.locator(":disabled")).waitFor();
        } finally {
          await unrouteAndWait(page, lost.release);
        }
        await page.getByTestId("prompt-refused").waitFor({ state: "detached" });
        await prompt().fill(`${MINE} and more`);
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: `${MINE} and more`, by: null });
        assert.equal(await page.getByTestId("drafted-text").count(), 0);
      });
    }

    test("the user's words from a plugin are another text, and words saved again are the user's (#89)", LIMIT, async () => {
      await start();
      const offer = page.getByTestId("drafted-text");
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "saved before" });
      await prompt().fill(MINE);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE });
      // A plugin saves what the user saved once.
      await draftFromOutside({ ...ASSISTANT, text: "saved before" });
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await offer.filter({ hasText: "saved before" }).getByRole("button", { name: "Use this text" }).waitFor();
      // The user saves the words that just arrived.
      await draftFromOutside({ ...ASSISTANT, text: "just arrived" });
      await boxHolds("just arrived");
      await prompt().press("Control+End");
      await prompt().pressSequentially("!");
      await prompt().press("Backspace");
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "just arrived", by: null });
      await draftFromOutside({ ...ASSISTANT, text: "arrived after it" });
      await offer.filter({ hasText: "just arrived" }).getByRole("button", { name: "Put back" }).waitFor();
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
    });

    for (const how of ["refused", "lost before the core got it"]) test(`an earlier draft is not taken for the user's text after a Put back of the negative prompt was ${how} (#84)`, LIMIT, async () => {
      await start();
      await negative().fill(MINE_NOT);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "saved before", negative: MINE_NOT });
      const lines = page.getByTestId("drafted-negative");
      const putBack = lines.filter({ hasText: MINE_NOT }).getByRole("button", { name: "Put back" });
      for (const n of [1, 2]) {
        await draftFromOutside({ ...ASSISTANT, negative: `not wanted in draft ${n}` });
        await until("the draft is shown", async () => (await negative().inputValue()) === `not wanted in draft ${n}` || undefined);
      }
      const refuse = (route: Route) => how !== "refused" ? route.abort() : route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ detail: "disk full" }) });
      await page.route("**/gaps/*/*/prompt", refuse);
      try {
        await putBack.click();
        await page.getByTestId("inspector-error").waitFor();
      } finally {
        await page.unroute("**/gaps/*/*/prompt", refuse);
      }
      assert.equal(await negative().inputValue(), "not wanted in draft 2");
      const finish = await draft();
      const drafted = await finish();
      await savedAs({ negative: drafted.negative });
      await putBack.waitFor();
      assert.equal(await lines.count(), 1, "draft 2 is not offered as a replaced text");
    });

    test("texts the user saved stay the user's when the same draft goes in again (#84)", LIMIT, async () => {
      await start();
      const drafted = await (await draft())();
      await savedAs(drafted);
      for (const box of [prompt(), negative()]) {
        await box.press("Control+End");
        await box.pressSequentially("!");
        await box.press("Backspace");
      }
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ ...drafted, by: null });
      // The same draft comes from the cache at once.
      const again = page.waitForResponse((res) => res.request().method() === "PUT" && res.url().endsWith("/prompt"));
      again.catch(() => undefined); // awaited below, unless the click fails
      await page.getByTestId("draft-prompt").click();
      assert.equal((await again).status(), 200);
      await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
      await draftFromOutside();
      for (const [line, text] of [["drafted-text", drafted.text], ["drafted-negative", drafted.negative]] as const) {
        await page.getByTestId(line).filter({ hasText: text }).getByRole("button", { name: "Put back" }).waitFor();
      }
    });

    test("a text from outside that was edited and changed back without saving is the user's (#84)", LIMIT, async () => {
      await start();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "saved before" });
      await draftFromOutside({ ...ASSISTANT, text: "arrived" });
      await boxHolds("arrived");
      await prompt().press("Control+End");
      await prompt().pressSequentially("!");
      await prompt().press("Backspace");
      await draftFromOutside({ ...ASSISTANT, text: "arrived later" });
      const offer = page.getByTestId("drafted-text");
      const use = offer.filter({ hasText: "arrived later" }).getByRole("button", { name: "Use this text" });
      await use.waitFor();
      assert.equal(await prompt().inputValue(), "arrived");
      await use.click();
      await boxHolds("arrived later");
      await offer.filter({ hasText: /arrived(?! later)/ }).getByRole("button", { name: "Put back" }).waitFor();
    });

    for (const typedOn of [false, true]) test(`of two quick Put backs with Ctrl+S while the first is on its way, the last one stays${typedOn ? ", also when the negative prompt is typed in" : ""} (#84)`, LIMIT, async () => {
      await start();
      const offer = page.getByTestId("drafted-text");
      const putBack = (text: string) => offer.filter({ hasText: text }).getByRole("button", { name: "Put back" });
      for (const [mine, written] of [["my first", "written 1"], ["my second", "written 2"]] as const) {
        await prompt().fill(mine);
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: mine });
        await draftFromOutside({ text: written, by: null });
        await putBack(mine).waitFor();
      }
      await prompt().fill("being typed");
      const held = await holdPutText("my first");
      try {
        await putBack("my first").click();
        await held.arrived;
        await putBack("my second").click();
        if (typedOn) await negative().fill("new negative");
        await page.keyboard.press("Control+s");
        held.release();
      } finally {
        await unrouteAndWait(page, held.release);
      }
      await savedAs({ text: "my second", by: null, ...(typedOn && { negative: "new negative" }) });
      await boxHolds("my second");
      await putBack("my first").waitFor();
      await putBack("being typed").waitFor();
    });

    test("after two drafts, Put back offers the second one as another text, until the next draft (#84)", LIMIT, async () => {
      await start();
      await prompt().fill(MINE);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: MINE });
      const offer = page.getByTestId("drafted-text");
      const first = await (await draft())();
      await savedAs({ text: first.text });
      await page.getByTestId("prompt-plugin-select").selectOption("prompt.fake-template");
      const second = await (await draft())();
      assert.notEqual(second.text, first.text);
      await savedAs({ text: second.text });
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).click();
      await savedAs({ text: MINE, by: null });
      await offer.filter({ hasText: second.text }).getByRole("button", { name: "Use this text" }).waitFor();
      await draftFromOutside({ ...ASSISTANT, text: "the third draft" });
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1, "the second draft is not kept as a replaced text");
    });

    /** Presses Draft prompt for the gap on screen while the queue is paused; answers the id of its job. */
    const queueDraft = async (known: readonly string[] = []) => {
      await page.getByTestId("draft-prompt").and(page.locator(":enabled")).click();
      await page.getByTestId("draft-prompt").filter({ hasText: "Drafting…" }).waitFor();
      return until("the draft's job is queued", async () => (await jobs()).find((job) => job.state === "queued" && !known.includes(job.id))?.id);
    };
    const draftedBy = (id: string) => until("the draft's job ended", async () => {
      const data = (await jobs()).find((job) => job.id === id && job.state === "succeeded")?.data;
      return data && String(data.prompt);
    });

    test("drafts asked for in two gaps both go in (#84)", LIMIT, async () => {
      await start();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "saved before" });
      await call(env.client.api.POST("/jobs/pause"));
      const first = await queueDraft();
      await showGap("c002->c003");
      await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
      const second = await queueDraft([first]);
      await showGap("c001->c002");
      await page.getByTestId("draft-prompt").filter({ hasText: "Drafting…" }).waitFor();
      await call(env.client.api.POST("/jobs/resume"));
      const texts = [await draftedBy(first), await draftedBy(second)];
      await savedAs({ text: texts[0]! });
      await boxHolds(texts[0]!);
      await page.getByTestId("drafted-text").filter({ hasText: "saved before" }).getByRole("button", { name: "Put back" }).waitFor();
      await showGap("c002->c003");
      await boxHolds(texts[1]!);
      await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
    });

    /** The first gap of an untitled project, which Save as can copy, with both texts saved. */
    const startUntitled = async () => {
      await start();
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "saved before", negative: "not wanted before" });
      const { project, folder } = await call(env.client.api.GET("/project"));
      const files = project.cuts.map(({ src }) => path.join(folder, src));
      await call(env.client.api.POST("/project/untitled"));
      await call(env.client.api.POST("/cuts/import", { body: { files } }));
      const { project: { cuts }, folder: untitled } = await call(env.client.api.GET("/project"));
      const [a, b] = cuts.map(({ id }) => id);
      await page.getByTestId("project-name").filter({ hasNotText: path.basename(folder) }).waitFor();
      const showFirstGap = async () => {
        await page.getByTestId("workspace-fill").click();
        await settleShownGap(env, page);
        await showGap(`${a}->${b}`);
        await settleShownGap(env, page);
        if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      };
      await showFirstGap();
      await prompt().fill("saved before");
      await page.getByTestId("fill-advanced-toggle").focus();
      const ownPrompt = async () => (await call(env.client.api.GET("/project"))).project.gaps.find((gap) => gap.after === a && gap.before === b)?.prompt;
      await until("the text is saved", async () => (await ownPrompt())?.text === "saved before" || undefined);
      let copies = 0;
      const saveAs = async () => {
        const target = path.join(env.work, `draft-copy-${Date.now()}-${(copies += 1)}`);
        await call(env.client.api.POST("/project/save-as", { body: { folder: untitled, target } }));
        await page.getByTestId("project-name").filter({ hasText: path.basename(target) }).waitFor();
      };
      return { ownPrompt, saveAs, showFirstGap };
    };

    test("a draft whose job ended goes in, also when Save as comes before the page has its result (#84)", LIMIT, async () => {
      const { ownPrompt, saveAs, showFirstGap } = await startUntitled();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      let id = "";
      // The page learns of the end from the event stream or by reading the job. The route is there for a loaded page only.
      await page.routeWebSocket(/\/events/, (socket) => {
        socket.connectToServer().onMessage((message) => {
          if (id && String(message).includes(id)) void gate.then(() => socket.send(message));
          else socket.send(message);
        });
      });
      await page.reload();
      await showFirstGap();
      await call(env.client.api.POST("/jobs/pause"));
      id = await queueDraft();
      await page.route(`**/jobs/${id}`, async (route) => {
        await gate;
        await route.continue();
      });
      let text: string;
      try {
        await call(env.client.api.POST("/jobs/resume"));
        text = await draftedBy(id);
        // The core refuses Save as while a job is queued or running.
        await saveAs();
        await page.getByTestId("draft-prompt").filter({ hasText: "Drafting…" }).waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
      await boxHolds(text);
      await until("the draft is saved", async () => (await ownPrompt())?.text === text || undefined);
      await page.getByTestId("drafted-text").filter({ hasText: "saved before" }).getByRole("button", { name: "Put back" }).waitFor();
      await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
    });

    test("the part of a draft that does not go in is offered, also after Save as during its save (#84)", LIMIT, async () => {
      const { saveAs } = await startUntitled();
      await call(env.client.api.POST("/jobs/pause"));
      const id = await queueDraft();
      await prompt().fill(MINE);
      const release = await hold();
      try {
        const saving = page.waitForRequest((request) => request.method() === "PUT" && request.postDataJSON()?.negative !== undefined);
        saving.catch(() => undefined); // awaited below, unless a step before fails
        await call(env.client.api.POST("/jobs/resume"));
        const text = await draftedBy(id);
        await saving;
        await saveAs();
        release();
        await page.getByTestId("drafted-text").filter({ hasText: text }).getByRole("button", { name: "Use this text" }).waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
      assert.equal(await prompt().inputValue(), MINE);
    });

    test("an empty draft counts as no draft, and Fill says so (#84)", LIMIT, async () => {
      await offeredBeside(MINE);
      const offer = page.getByTestId("drafted-text");
      const said = page.getByTestId("inspector-error");
      await page.getByTestId("prompt-plugin-select").selectOption("prompt.fake-template");
      const draftWith = async (settings: { template: string; negative: string }) => {
        await page.route("**/jobs", async (route) => {
          if (route.request().method() !== "POST") return route.continue();
          const body = route.request().postDataJSON() as object;
          return route.fulfill({ response: await fetchRoute(route, { postData: JSON.stringify({ ...body, settings }) }) });
        });
        try {
          await page.getByTestId("draft-prompt").click();
          await said.waitFor();
          await page.getByTestId("draft-prompt").filter({ hasText: "Draft prompt" }).waitFor();
        } finally {
          await unrouteAndWait(page);
        }
      };
      const before = await saved();
      await draftWith({ template: "  ", negative: "" });
      assert.equal(await said.innerText(), "The draft is empty. Your texts stay as they are.");
      assert.deepEqual(await saved(), before);
      assert.equal(await offer.count(), 1, "the draft from before is still offered");

      await draftWith({ template: "", negative: "only this one" });
      assert.equal(await said.innerText(), "The draft has no prompt. Yours stays as it is.");
      await savedAs({ ...before, negative: "only this one" });
      assert.equal(await prompt().inputValue(), MINE);
      assert.equal(await offer.count(), 1, "the draft from before is still offered");
    });

    test("what a draft says shows at its own gap only (#84)", LIMIT, async () => {
      await start();
      const said = page.getByTestId("inspector-error");
      await page.getByTestId("prompt-plugin-select").selectOption("prompt.fake-template");
      await call(env.client.api.POST("/jobs/pause"));
      await page.route("**/jobs", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        const body = route.request().postDataJSON() as object;
        return route.fulfill({ response: await fetchRoute(route, { postData: JSON.stringify({ ...body, settings: { template: "  ", negative: "" } }) }) });
      });
      try {
        await queueDraft();
      } finally {
        await unrouteAndWait(page);
      }
      await showGap("c002->c003");
      const ended = page.waitForEvent("console", (message) => message.text().startsWith("fill: the draft has no prompt"));
      await call(env.client.api.POST("/jobs/resume"));
      await ended;
      await showGap("c001->c002");
      await said.waitFor();
      assert.equal(await said.innerText(), "The draft is empty. Your texts stay as they are.");
      await showGap("c002->c003");
      assert.equal(await said.count(), 0, "the message of the first gap shows at the second one");
    });

    test("a draft of a gap that is gone says nothing at another gap (#84)", LIMIT, async () => {
      await start();
      await call(env.client.api.POST("/jobs/pause"));
      await queueDraft();
      await call(env.client.api.POST("/cuts/delete", { body: { ids: ["c001"] } }));
      await showGap("c002->c003");
      const refused = page.waitForEvent("console", (message) => message.text().startsWith("fill: a drafted prompt was not saved"));
      await call(env.client.api.POST("/jobs/resume"));
      await refused;
      await prompt().fill("typed afterwards");
      await page.getByTestId("fill-advanced-toggle").focus();
      await until("the text of the gap that is left is saved", async () =>
        (await call(env.client.api.GET("/project"))).project.gaps.find((gap) => gap.after === "c002" && gap.before === "c003")?.prompt?.text === "typed afterwards" || undefined);
      assert.equal(await page.getByTestId("inspector-error").count(), 0, "the message of the gone gap shows at another one");
    });

    test("a long word without spaces wraps in an offered text (#84)", LIMIT, async () => {
      await start();
      const word = "longword".repeat(40);
      await prompt().fill(word);
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: word });
      await draftFromOutside();
      const line = page.getByTestId("drafted-text").filter({ hasText: word });
      await line.waitFor();
      const [row, panel] = await Promise.all([line.boundingBox(), page.getByTestId("fill-inspector").boundingBox()]);
      assert.ok(row && panel);
      assert.ok(row.x + row.width <= panel.x + panel.width, `the row ends at ${row.x + row.width}, the panel at ${panel.x + panel.width}`);
      assert.equal(await line.evaluate((el) => el.scrollWidth <= el.clientWidth), true, "the text is as wide as its row");
    });

    for (const how of ["a plugin repeats it", "somebody repeats it while the other one is dismissed"]) test(`a text offered with Put back stays when ${how} (#84)`, LIMIT, async () => {
      await start();
      const offer = page.getByTestId("drafted-text");
      const putBack = (text: string) => offer.filter({ hasText: text }).getByRole("button", { name: "Put back" });
      for (const [mine, written] of [["first text", "written 1"], ["second text", "written 2"]] as const) {
        await prompt().fill(mine);
        await page.getByTestId("fill-advanced-toggle").focus();
        await savedAs({ text: mine });
        await draftFromOutside({ ...ASSISTANT, text: written });
        await putBack(mine).waitFor();
      }
      const dismissed = how !== "a plugin repeats it";
      if (dismissed) await offer.filter({ hasText: "second text" }).getByRole("button", { name: "Dismiss" }).click();
      await draftFromOutside({ text: "first text", by: dismissed ? null : ASSISTANT.by });
      await boxHolds("first text");
      if (dismissed) await page.getByTestId("dismissed-text").getByRole("button", { name: "Undo" }).click();
      await putBack("second text").click();
      await savedAs({ text: "second text", by: null });
      await putBack("first text").waitFor();
      await draftFromOutside({ ...ASSISTANT, text: "written 3" });
      await putBack("second text").waitFor();
      await putBack("first text").waitFor();
    });

    test("a Put back that Fill was left during is settled while Fill is not on screen (#89)", LIMIT, async () => {
      await offeredBeside(MINE);
      const offer = page.getByTestId("drafted-text");
      await offer.getByRole("button", { name: "Use this text" }).click();
      await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).waitFor();
      // The project holds the edited text before the page knows it. With a Put back pressed before that, the text counts as
      // unsaved, so leaving Fill saves it again, and stays when that fails too. The badge names the writer in the version
      // the page has: first the draft's, so that "manual" can only come from the edited text.
      const writer = page.getByTestId("gap-prompt-by");
      await writer.filter({ hasText: "prompt.template@" }).waitFor();
      await prompt().fill("edited draft");
      await page.getByTestId("fill-advanced-toggle").focus();
      await savedAs({ text: "edited draft", by: null });
      await writer.filter({ hasText: "manual" }).waitFor();
      const lost = await loseAnswers(false);
      try {
        await offer.filter({ hasText: MINE }).getByRole("button", { name: "Put back" }).click();
        await page.getByTestId("workspace-arrange").click();
        await page.getByTestId("fill-workspace").waitFor({ state: "detached" });
        await lost.drop(() => savedAs({ text: MINE, by: null }));
      } finally {
        await unrouteAndWait(page, lost.release);
      }
      await backToGap();
      await boxHolds(MINE);
      await offer.filter({ hasText: "edited draft" }).getByRole("button", { name: "Put back" }).waitFor();
      assert.equal(await offer.count(), 1);
      await page.getByTestId("prompt-meta").waitFor({ state: "detached" });
    });

    test("a skipped queued save keeps the refusal line, while a sent save clears it even if typed on (point 26)", LIMIT, async () => {
      await start();
      const sentTexts: string[] = [];
      let releaseA!: () => void;
      const gateA = new Promise<void>((resolve) => (releaseA = resolve));
      let hitA!: () => void;
      const arrivedA = new Promise<void>((resolve) => (hitA = resolve));
      let releaseC!: () => void;
      const gateC = new Promise<void>((resolve) => (releaseC = resolve));
      let hitC!: () => void;
      const arrivedC = new Promise<void>((resolve) => (hitC = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        const body = route.request().postDataJSON() as { text?: string } | null;
        if (body?.text !== undefined) sentTexts.push(body.text);
        if (body?.text === "refused A") {
          hitA();
          await gateA;
          await route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ detail: "disk full" }) });
          return;
        }
        if (body?.text === "saved C") {
          hitC();
          await gateC;
          await route.continue();
          return;
        }
        await route.continue();
      });
      try {
        // 1. Save A is held and refused; B is queued behind A; C is typed so B skips itself and must NOT clear prompt-refused.
        const refusedA = page.waitForResponse((res) =>
          res.status() === 422 && res.request().method() === "PUT" && res.url().endsWith("/prompt"));
        refusedA.catch(() => undefined);
        await prompt().fill("refused A");
        await page.getByTestId("fill-advanced-toggle").focus();
        await arrivedA;
        await prompt().fill("skipped B");
        await page.getByTestId("fill-advanced-toggle").focus();
        await prompt().fill("saved C");
        releaseA();
        assert.equal((await refusedA).status(), 422);
        await page.getByTestId("prompt-refused").filter({ hasText: "The prompt is not saved" }).waitFor();
        assert.ok(!sentTexts.includes("skipped B"), "saveField skipped the stale queued save using stillToSave");
        assert.equal(await prompt().inputValue(), "saved C");

        // 2. Save C is really sent, and the user types D while it is in flight: once C succeeds, prompt-refused goes away.
        const okC = page.waitForResponse((res) =>
          res.status() === 200 && res.request().method() === "PUT" && res.url().endsWith("/prompt"));
        okC.catch(() => undefined);
        await page.getByTestId("fill-advanced-toggle").focus();
        await arrivedC;
        await prompt().fill("typed D");
        releaseC();
        assert.equal((await okC).status(), 200);
        await page.getByTestId("prompt-refused").waitFor({ state: "detached" });
      } finally {
        await unrouteAndWait(page, () => {
          releaseA();
          releaseC();
        });
      }
      await savedAs({ text: "saved C", by: null });
      assert.equal(await prompt().inputValue(), "typed D");
    });
  });
}
