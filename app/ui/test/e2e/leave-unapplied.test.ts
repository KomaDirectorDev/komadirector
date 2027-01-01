// An intent, page splits, a mask or a key offset that is not applied when it would go away, in Chromium and
// WebKit with the mock shell: a workspace switch, New, Open, Reopen, Close and the end of the app stop once and name
// it, and go on when the user does the same again. What counts as "the same again" is tested here for typed text
// too. A move within one workspace that drops it (another gap, the flipbook, another page, the grid)
// stops the same way, and one that drops nothing goes at once. Fill keeps an offset per key and the suggested
// steps per gap. The native question of an untitled project is tested in shell-electron/test/close-typed.test.ts.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test as nodeTest } from "node:test";
import type { Browser, ConsoleMessage, Page } from "playwright-core";
import { seedFlipbook } from "../../../test/flipbook-fixture.ts";
import { BROWSERS, type Env, browserNames, fetchRoute, openUi, projectSwitch, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, watchProjectSwitch, writeImages } from "./harness.ts";

interface CloseAnswer { proceed: boolean; unapplied?: string[] }
type Driver = {
  dropFiles(paths: string[]): void;
  stubOpenDialog(paths: string[] | null | Promise<string[] | null>): void;
  stubSaveDialog(path: string | null): void;
  clickMenu(command: string): void;
  closeWindow(saved?: boolean): Promise<CloseAnswer>;
};
type WithDriver = { __komaDirectorMockDriver: Driver };

// Suggested steps must come from the deterministic fake even on a developer's machine.
delete process.env.GEMINI_API_KEY;

const PROMPTS = "**/gaps/*/*/prompt";
const LENGTHS = "**/timeline/items/*";
/** Asking again counts only this long after the reason came up (`AGAIN_AFTER_MS` in ui/src/frame/leaving.ts). */
const AGAIN_AFTER_MS = 1_000;
const INTENT = "the intent (Save intent)";
const PROMPT = "a gap prompt (Save prompt)";
const MASK = "the mask (Regenerate)";
const KEY_OFFSET = "a key offset (Move)";
const SPLITS = "the page splits (Apply splits)";
const SUGGESTIONS = "the suggested steps (Add suggestion)";

/**
 * The tests are dealt out to this many parts that run side by side, each with a core and a page of its own: the UI
 * suite of the CI has a time limit, and most of a test here is waiting.
 */
const PARTS = 3;

/** Defines the tests of one part for one browser. */
function definePart(name: string, part: number): void {
  describe(`part ${part + 1} (${name})`, { concurrency: 1 }, () => {
    let defined = 0;
    const test = (title: string, run: () => Promise<void>): void => {
      if (defined % PARTS === part) void nodeTest(title, run);
      defined += 1;
    };
    let env: Env;
    let browser: Browser;
    let page: Page;
    let other: string;
    let count = 0;
    const activeReleasers: (() => void)[] = [];
    afterEach(saveOnFailure(() => page, `leave-unapplied (${name}, ${part + 1})`));
    afterEach(() => unrouteAndWait(page, activeReleasers.splice(0)));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      other = (await call(env.client.api.GET("/project"))).folder;
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const clickMenu = (command: string) =>
      page.evaluate((c) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c), command);
    const stubOpen = (folder: string) =>
      page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog([f]), folder);
    /** Closes the window as the Electron shell reports it; answers what the page tells the shell. */
    const closeWindow = (saved?: boolean) =>
      page.evaluate((s) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.closeWindow(s), saved);
    const project = () => call(env.client.api.GET("/project"));
    const prompt = () => page.getByTestId("gap-prompt");
    const frames = () => page.getByLabel("Duration in frames");
    const intent = () => page.getByTestId("intent-card").locator("textarea").first();
    const notice = () => page.getByTestId("save-notice");
    const says = (text: string | RegExp) =>
      page.locator("[data-testid=save-notice][data-kind=failed]").filter({ hasText: text }).waitFor({ timeout: 10_000 });
    const names = (label: string) => says(`Not applied yet, so not saved: ${label}. Do it again to leave without saving it.`);
    const onWorkspace = (id: string) => page.locator(`[data-testid=workspace-${id}][aria-pressed=true]`).waitFor({ timeout: 5_000 });
    const isOn = async (id: string) => (await page.getByTestId(`workspace-${id}`).getAttribute("aria-pressed")) === "true";
    const shows = (text: string | RegExp) => page.getByTestId("project-name").filter({ hasText: text }).waitFor({ timeout: 10_000 });
    const noProject = () => page.getByTestId("no-project").waitFor({ timeout: 10_000 });
    /** Until doing the same again counts. */
    const read = () => page.waitForTimeout(AGAIN_AFTER_MS + 100);
    /** Longer than the UI needs for a wrong switch. */
    const settle = () => page.waitForTimeout(400);
    const question = () => page.getByTestId("close-untitled");

    /** Waits until the project the core has open is shown in Fill, with its gap classified. */
    const showFill = async () => {
      const { folder, untitled } = await project();
      await shows(untitled ? /^Untitled$/ : path.basename(folder));
      await clickMenu("workspace.fill");
      await settleShownGap(env, page);
    };
    /** A new saved project with cuts, shown in Fill. */
    const start = async (cuts = 2) => {
      await projectWithCuts(env, cuts);
      await showFill();
    };
    const startUntitled = async () => {
      // By way of another project: one untitled project is named like the next.
      await call(env.client.api.POST("/project/open", { body: { folder: other } }));
      await shows(path.basename(other));
      await call(env.client.api.POST("/project/untitled"));
      const images = await writeImages(path.join(env.work, `untitled-${(count += 1)}`), 2);
      await call(env.client.api.POST("/cuts/import", { body: { files: images } }));
      await showFill();
    };
    const typeIntent = async (text = "she turns around") => {
      if (!(await intent().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      await intent().fill(text);
    };
    const showPrompt = async () => {
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      await prompt().waitFor();
    };
    const showLength = async () => {
      await clickMenu("workspace.timeline");
      await page.locator(".timeline-clip button").first().click();
      await frames().waitFor();
    };
    /** Gives the gap a candidate and focuses it, so its mask can be opened. */
    const makeCandidate = async () => {
      const [cutA, cutB] = (await project()).project.cuts;
      const job = await call(env.client.api.POST("/jobs", { body: {
        pluginId: "generate.fake-blend", input: { cut_a: cutA!.src, cut_b: cutB!.src, count: 1 }, gap: [cutA!.id, cutB!.id], seed: 3,
      } }));
      assert.ok(job.id);
      await page.getByTestId("candidate-item").first().click({ timeout: 15_000 });
      await settleShownGap(env, page);
    };
    const paintMask = async () => {
      await makeCandidate();
      await page.getByTestId("candidate-mask").click();
      await page.locator("[data-testid=mask-invert]:enabled").click();
      await page.locator("[data-testid=mask-undo]:enabled").waitFor();
    };
    const refuse = (url: string) => page.route(url, (route) => route.fulfill({
      status: 500,
      contentType: "application/json",
      headers: { "Access-Control-Allow-Origin": env.origin },
      body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
    }));
    /** Holds requests for `url` until `release`. */
    const hold = async (url: string) => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      activeReleasers.push(release);
      const asked = page.waitForRequest(url, { timeout: 10_000 });
      asked.catch(() => undefined); // not every test sends one
      await page.route(url, async (route) => {
        await gate;
        await route.continue();
      });
      return { release, asked };
    };
    /** An assistant's request to show something: the core passes it on to the page. */
    const assistant = (command: "show_workspace" | "select_gap", args: Record<string, string>) =>
      call(env.client.api.POST("/assistant/ui", { body: { command, args } }));

    /** What is not applied: how it gets on screen, its name, and how to see that it is still there. */
    const drafts: Record<string, { label: string; make: () => Promise<void>; there: () => Promise<boolean>; elsewhere: string }> = {
      intent: {
        label: INTENT, elsewhere: "arrange",
        make: async () => { await start(); await typeIntent(); },
        there: async () => (await intent().inputValue()) === "she turns around",
      },
      splits: {
        label: SPLITS, elsewhere: "timeline",
        make: async () => {
          await start();
          await clickMenu("workspace.arrange");
          const [file] = await writeImages(path.join(env.work, `page-${(count += 1)}`), 1, "page");
          await call(env.client.api.POST("/pages/import", { body: { path: file! } }));
          await page.getByTestId("open-page-view").click();
          await page.getByTestId("add-split").click();
        },
        there: async () => (await page.getByTestId("split-polygon").count()) > 0,
      },
      mask: {
        label: MASK, elsewhere: "arrange",
        make: async () => { await start(); await paintMask(); },
        there: async () => Number(await page.getByTestId("mask-canvas").getAttribute("data-coverage", { timeout: 1_000 }).catch(() => "0")) > 0,
      },
      "key offset": {
        label: KEY_OFFSET, elsewhere: "arrange",
        make: async () => {
          await start(5);
          await seedFlipbook(env.client);
          await call(env.client.api.POST("/timeline/build", { body: { folder: (await project()).folder } }));
          await page.locator("[data-testid=key-offset-input]:enabled").waitFor();
          await settleShownGap(env, page);
          await page.getByTestId("key-offset-input").fill("2");
        },
        there: async () => (await page.getByTestId("key-offset-input").inputValue()) === "2",
      },
    };
    for (const [what, { label, make, there, elsewhere }] of Object.entries(drafts)) {
      const ways: Record<string, { go: () => Promise<void>; gone: () => Promise<void>; sends?: "untitled" | "open" | "close" }> = {
        "a workspace switch": { go: () => clickMenu(`workspace.${elsewhere}`), gone: () => onWorkspace(elsewhere) },
        New: { sends: "untitled", go: () => clickMenu("project.new"), gone: () => shows(/^Untitled$/) },
        Open: { sends: "open", go: async () => { await stubOpen(other); await clickMenu("project.open"); }, gone: () => shows(path.basename(other)) },
        Close: { sends: "close", go: () => clickMenu("project.close"), gone: noProject },
      };
      // Every way out for the intent; the others share the code from there on, so one of theirs is followed to its end.
      if (what === "intent") {
        for (const [way, { go, gone, sends }] of Object.entries(ways)) {
          test(`${what}: ${way} stops and names it; asked again it goes on`, async () => {
            await make();
            const { folder, revision } = await project();
            await go();
            await names(label);
            assert.equal(await there(), true, "still on screen");
            const now = await project();
            assert.deepEqual([now.folder, now.revision], [folder, revision], "nothing is applied, and the project stays open");
            await read();
            await (sends ? projectSwitch(page, sends, go) : go());
            await gone();
            assert.equal(await notice().count(), 0, "the reason goes with it");
          });
        }
      } else {
        test(`${what}: every way out stops and names it; the last one asked again goes on`, async () => {
          await make();
          const { folder, revision } = await project();
          for (const [way, { go }] of Object.entries(ways)) {
            if (await notice().count()) await page.getByTestId("dismiss-save-notice").click(); // the next one is new
            await go();
            await names(label);
            assert.equal(await there(), true, `still on screen after ${way}`);
          }
          assert.equal((await closeWindow()).proceed, false);
          const now = await project();
          assert.deepEqual([now.folder, now.revision], [folder, revision], "nothing is applied, and the project stays open");
          await read();
          assert.equal((await closeWindow()).proceed, true);
        });
      }

      if (what === "intent") test(`${what}: closing the window stops and names it; asked again it closes`, async () => {
        await make();
        assert.equal((await closeWindow()).proceed, false);
        await names(label);
        assert.equal(await there(), true);
        await read();
        assert.equal((await closeWindow()).proceed, true);
      });
    }

    test("typed text that cannot be saved is named together with what is not applied", async () => {
      await start();
      await showPrompt();
      await refuse(PROMPTS);
      await prompt().fill("no room for this");
      await typeIntent();
      await clickMenu("workspace.arrange");
      await says(/^Not saved: No space left on device\. Still only on screen: /);
      await says(INTENT);
      await says(PROMPT);
      await read();
      await clickMenu("workspace.arrange");
      await onWorkspace("arrange");
    });

    test("text that can be saved is saved, and only the intent stops the switch", async () => {
      await start();
      await showPrompt();
      await prompt().fill("saved on the way");
      await typeIntent();
      await clickMenu("workspace.arrange");
      await names(INTENT);
      assert.equal((await project()).project.gaps[0]?.prompt.text, "saved on the way");
    });

    test("an intent typed back to what is saved stops nothing", async () => {
      await start();
      await typeIntent();
      await intent().fill("");
      await clickMenu("workspace.arrange");
      assert.equal(await isOn("arrange"), true, "at once");
    });

    test("another destination is not the same again", async () => {
      await start();
      await typeIntent();
      await clickMenu("workspace.timeline");
      await names(INTENT);
      await read();
      await clickMenu("workspace.arrange");
      await settle();
      assert.equal(await isOn("fill"), true);
      await clickMenu("project.close");
      await settle();
      assert.equal(await intent().inputValue(), "she turns around");
      await read();
      await projectSwitch(page, "close", () => clickMenu("project.close"));
      await noProject();
    });

    test("another destination does not give up typed text either", async () => {
      await start();
      await showPrompt();
      await refuse(PROMPTS);
      await prompt().fill("no room for this");
      await clickMenu("workspace.timeline");
      await says("No space left on device");
      await read();
      await clickMenu("workspace.arrange");
      await settle();
      assert.equal(await prompt().inputValue(), "no room for this");
      await read();
      await clickMenu("workspace.arrange");
      await onWorkspace("arrange");
    });

    test("a held key gives nothing up however long it is held; pressed again it does", async () => {
      await start();
      await typeIntent();
      await page.keyboard.down("Control");
      for (let n = 0; n < 20; n += 1) {
        await page.keyboard.down("1"); // the first is the press, the others are its repeats
        await clickMenu("workspace.arrange");
        await page.waitForTimeout(100);
      }
      await page.keyboard.up("1");
      await clickMenu("workspace.arrange"); // the last repeat, arriving after the key is up
      await names(INTENT);
      assert.equal(await isOn("fill"), true);
      await read();
      await page.keyboard.down("1");
      await clickMenu("workspace.arrange");
      await onWorkspace("arrange");
      await page.keyboard.up("1");
      await page.keyboard.up("Control");
    });

    for (const [modifier, key, what] of [["Control", "1", "the intent"], ["Alt", "F4", "text that cannot be saved"]] as const) {
      test(`${modifier} held down before ${key} is pressed once: that is a new action, and gives up ${what}`, async () => {
        await start();
        if (key === "1") await typeIntent();
        else {
          await showPrompt();
          await refuse(PROMPTS);
          await prompt().fill("no room for this");
        }
        /** The command the key stands for; answers whether it went through. */
        const command = async () => {
          if (key === "F4") return (await closeWindow()).proceed;
          await clickMenu("workspace.arrange");
          return isOn("arrange");
        };
        assert.equal(await command(), false);
        await says("Do it again to leave without saving it.");
        await read();
        for (let n = 0; n < 8; n += 1) {
          await page.keyboard.down(modifier); // the first is the press, the others are its repeats
          await page.waitForTimeout(100);
        }
        await page.keyboard.down(key);
        assert.equal(await command(), true);
        await page.keyboard.up(key);
        await page.keyboard.up(modifier);
      });
    }

    test("a mask opened while the prompt was still being saved is no change; a prompt changed in it is", async () => {
      await start();
      await makeCandidate();
      await showPrompt();
      const { release, asked } = await hold(PROMPTS);
      try {
        await prompt().fill("typed, then the mask");
        await page.getByTestId("candidate-mask").click();
        await asked;
        await page.locator("[data-testid=mask-invert]:enabled").waitFor();
        release();
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.waitForFunction(() => document.querySelector<HTMLTextAreaElement>("[data-testid=mask-prompt]")?.value === "typed, then the mask",
        undefined, { timeout: 3_000 }).catch(() => undefined); // the switch below tells what is wrong otherwise
      assert.equal((await project()).project.gaps[0]?.prompt.text, "typed, then the mask");
      await clickMenu("workspace.arrange");
      await settle();
      assert.equal(await isOn("arrange"), true, "nothing was painted or changed");
      await clickMenu("workspace.fill");
      await page.getByTestId("candidate-item").first().click();
      await page.getByTestId("candidate-mask").click();
      assert.equal(await page.getByTestId("mask-prompt").inputValue(), "typed, then the mask");
      await page.getByTestId("mask-prompt").fill("only for this mask");
      await clickMenu("workspace.arrange");
      await names(MASK);
    });

    test("clicking on without a pause gets out after a second", async () => {
      await start();
      await typeIntent();
      const began = Date.now();
      while (!(await isOn("arrange"))) {
        await clickMenu("workspace.arrange");
        assert.ok(Date.now() - began < 5_000, "kept in");
        await page.waitForTimeout(200);
      }
      assert.ok(Date.now() - began >= AGAIN_AFTER_MS, `out after ${Date.now() - began} ms`);
    });

    test("what is added after the reason is not given up, nor when the reason was dismissed", async () => {
      await start();
      await typeIntent();
      await clickMenu("workspace.arrange");
      await names(INTENT);
      await read();
      await intent().fill("she turns around, slowly");
      await clickMenu("workspace.arrange");
      await settle();
      assert.equal(await intent().inputValue(), "she turns around, slowly");
      await page.getByTestId("dismiss-save-notice").click();
      await read();
      await clickMenu("workspace.arrange");
      await names(INTENT);
      assert.equal(await isOn("fill"), true);
    });

    test("a file drop that was stopped first does not make the user's own switch the second", async () => {
      await start();
      const files = await writeImages(path.join(env.work, "dropped"), 1);
      await showLength();
      await refuse(LENGTHS);
      await frames().fill("43");
      await page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.dropFiles(f), files);
      await says("This screen stays open to keep it.");
      await read();
      await clickMenu("workspace.arrange");
      await says("Do it again to leave without saving it.");
      assert.equal(await frames().inputValue(), "43");
      await read();
      await clickMenu("workspace.arrange");
      await onWorkspace("arrange");
    });

    test("the assistant gives up nothing, however often it asks, and does not keep the user in", async () => {
      await start();
      await typeIntent();
      for (let n = 0; n < 2; n += 1) {
        await assistant("show_workspace", { workspace: "arrange" });
        await says("This screen stays open to keep it.");
        await read();
        assert.equal(await isOn("fill"), true, `after request ${n + 1}`);
      }
      await clickMenu("workspace.arrange");
      await names(INTENT);
      await read();
      await assistant("show_workspace", { workspace: "arrange" });
      await settle();
      await names(INTENT); // what the user was told still stands
      await clickMenu("workspace.arrange");
      await onWorkspace("arrange");
    });

    test("the assistant shows another gap only when that loses nothing", async () => {
      await start(3);
      const { project: { cuts } } = await project();
      const gap = { after: cuts[1]!.id, before: cuts[2]!.id };
      await paintMask();
      await assistant("select_gap", gap);
      await says("the mask (Regenerate). This screen stays open to keep it.");
      assert.equal(await page.getByTestId("mask-undo").isEnabled(), true);
      await page.getByTestId("mask-cancel").click();
      await typeIntent();
      await assistant("select_gap", gap);
      // The intent of the first gap is kept in Fill, so nothing holds the assistant back.
      await page.waitForFunction(() => document.querySelector<HTMLTextAreaElement>("[data-testid=intent-card] textarea")?.value === "");
    });

    test("a core that does not answer: pressing again too early, and once more while it waits, gives up nothing", async () => {
      await start();
      await showPrompt();
      const { release } = await hold(PROMPTS);
      try {
        await prompt().fill("never answered");
        await clickMenu("workspace.arrange");
        await says(/^Not saved: The core did not answer in time\./);
        await clickMenu("workspace.arrange"); // too early: another wait of 5 s
        await read();
        await clickMenu("workspace.arrange"); // no reason is on screen now
        await says(/^Not saved: The core did not answer in time\./);
        assert.equal(await prompt().inputValue(), "never answered");
        await read();
        await clickMenu("workspace.arrange");
        await onWorkspace("arrange");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    for (const [way, sends, go, gone] of [
      ["New", "untitled", () => clickMenu("project.new"), () => shows(/^Untitled$/)],
      ["Open", "open", async () => { await stubOpen(other); await clickMenu("project.open"); }, () => shows(path.basename(other))],
      ["Close", "close", () => clickMenu("project.close"), noProject],
    ] as const) {
      test(`text typed on while ${way} is under way is named, and reaches no other project`, async () => {
        const before = (await call(env.client.api.POST("/project/open", { body: { folder: other } }))).project.gaps[0]?.prompt.text ?? "";
        await start();
        await showPrompt();
        const { release, asked } = await hold(`**/project/${sends}`);
        try {
          await prompt().fill("first");
          await projectSwitch(page, sends, async () => {
            await go();
            await asked;
            await prompt().fill("first and more");
            release();
          });
        } finally {
          await unrouteAndWait(page, release);
        }
        await gone();
        await says(`Changed while ${way} was in progress, so not saved: ${PROMPT}.`);
        const { data } = await env.client.api.GET("/project");
        if (way === "Open") assert.equal(data?.project.gaps[0]?.prompt.text ?? "", before);
        else assert.ok(!JSON.stringify(data ?? null).includes("first and more"));
      });
    }

    // The tests above hold the request, so the core never answers an edit made meanwhile. It refuses each one at once
    // (409) while it makes the new project; leaving the field sends the text and gets that answer.
    for (const works of [true, false]) {
      test(`text the core refuses while New is under way says so; ${works ? "it is named once the new project shows": "New fails: it stays and can be saved"}`, async () => {
        await start();
        await showPrompt();
        const refused = page.getByTestId("prompt-refused");
        let end!: () => void;
        const gate = new Promise<void>((resolve) => (end = resolve));
        activeReleasers.push(end);
        const asked = page.waitForRequest("**/project/untitled", { timeout: 10_000 });
        await page.route("**/project/untitled", async (route) => {
          await gate;
          if (works) await route.continue();
          else await route.fulfill({
            status: 500, contentType: "application/json", headers: { "Access-Control-Allow-Origin": env.origin },
            body: JSON.stringify({ error: { type: "ProjectWriteError", message: "The new project could not be made" } }),
          });
        }, { times: 1 });
        await page.route(PROMPTS, (route) => route.fulfill({
          status: 409, contentType: "application/json", headers: { "Access-Control-Allow-Origin": env.origin },
          body: JSON.stringify({ error: { type: "ProjectChangedError", message: "the open project is being switched; this request was not run" } }),
        }));
        try {
          const finished = watchProjectSwitch(page, "untitled");
          await clickMenu("project.new");
          await asked;
          await prompt().fill("typed during New");
          await prompt().blur();
          await refused.filter({ hasText: "The prompt is not saved: the open project is being switched; this request was not run." }).waitFor({ timeout: 5_000 });
          assert.equal(await prompt().inputValue(), "typed during New");
          end();
          if (works) {
            await finished();
            await shows(/^Untitled$/);
            await says(`Changed while New was in progress, so not saved: ${PROMPT}.`);
            assert.ok(!JSON.stringify(await project()).includes("typed during New"));
            return;
          }
          await page.getByText("The new project could not be made").waitFor({ timeout: 5_000 });
          assert.equal(await prompt().inputValue(), "typed during New");
          assert.equal(await refused.count(), 1, "still not saved, and it still says so");
        } finally {
          await unrouteAndWait(page, end);
        }
        await page.getByTestId("save-prompt").click();
        await refused.waitFor({ state: "detached", timeout: 5_000 });
        assert.equal((await project()).project.gaps[0]?.prompt.text, "typed during New");
      });
    }

    /** The gap buttons of the strip, and the gap shown. */
    const gapButton = (n: number) => page.getByTestId("gap-select").nth(n);
    const shownGap = () => page.locator("[data-testid=gap-row][data-active=true]").getAttribute("data-gap-key");
    /** Asks for each way in turn: every one is another destination, so each is named anew and nothing is lost. */
    const allStop = async (ways: (() => Promise<unknown>)[], label: string, there: () => Promise<boolean>) => {
      for (const [n, go] of ways.entries()) {
        if (await notice().count()) await page.getByTestId("dismiss-save-notice").click();
        await go();
        await names(label);
        assert.equal(await there(), true, `still on screen after way ${n + 1}`);
      }
    };

    test("splits: another page and the grid stop and name them; asked again they are dropped; without any both go at once", async () => {
      const { make, there } = drafts.splits!;
      await make();
      const [file] = await writeImages(path.join(env.work, `page-${(count += 1)}`), 1, "second");
      await call(env.client.api.POST("/pages/import", { body: { path: file! } }));
      const pages = page.getByTestId("page-select");
      await pages.waitFor();
      const [first, second] = (await project()).project.pages.map((p) => p.id);
      const { revision } = await project();
      const toGrid = () => page.getByTestId("back-to-grid").click();
      await allStop([toGrid, () => pages.selectOption(second!)], SPLITS, there);
      assert.equal(await pages.inputValue(), first, "the list names the page shown");
      assert.equal((await project()).revision, revision, "nothing is applied");
      await read();
      await pages.selectOption(second!);
      assert.equal(await pages.inputValue(), second);
      assert.equal(await notice().count(), 0, "the reason goes with them");
      await pages.selectOption(first!);
      assert.equal(await pages.inputValue(), first, "nothing to lose: at once");
      assert.equal(await there(), false, "given up, so they do not come back");
      await page.getByTestId("add-split").click();
      await toGrid();
      await names(SPLITS);
      await read();
      await toGrid();
      await page.getByTestId("cut-count").waitFor();
      await page.getByTestId("open-page-view").click();
      await toGrid();
      assert.equal(await page.getByTestId("cut-count").count(), 1, "nothing to lose: at once");
    });

    test("a mask: another gap chosen by keyboard stops and names it, a held Enter does not drop it; Cancel is not stopped", async () => {
      await start(3);
      await paintMask();
      const mine = await shownGap();
      // The editor covers the strip, so only the keyboard gets there.
      await gapButton(1).focus();
      for (let n = 0; n < 13; n += 1) {
        await page.keyboard.down("Enter"); // the first is the press, the others are its repeats
        await page.waitForTimeout(100);
      }
      await page.keyboard.up("Enter");
      await names(MASK);
      assert.equal(await shownGap(), mine);
      assert.equal(await page.getByTestId("mask-undo").isEnabled(), true);
      await page.keyboard.press("Enter");
      assert.notEqual(await shownGap(), mine);
      assert.equal(await notice().count(), 0);
      await gapButton(0).click();
      assert.equal(await shownGap(), mine);
      assert.equal(await page.getByTestId("mask-editor").count(), 0, "the mask was given up, so its editor stays closed");
      await page.getByTestId("candidate-mask").click();
      await page.locator("[data-testid=mask-invert]:enabled").click();
      await page.getByTestId("mask-cancel").click();
      assert.equal(await page.getByTestId("mask-editor").count(), 0, "Cancel drops the mask at once");
      assert.equal(await notice().count(), 0);
    });

    test("a key offset: every way to another gap and the flipbook stop and name it; asked again it goes on", async () => {
      const { make, there } = drafts["key offset"]!;
      await make();
      const mine = await shownGap();
      for (const n of [0, 1]) await page.getByTestId("gap-batch-check").nth(n).click(); // selecting gaps for a batch shows no other gap
      await gapButton(0).click(); // nor does the gap already shown
      assert.equal(await notice().count(), 0);
      await showPrompt(); // the links of the selected gaps are beside it
      await allStop([
        () => page.getByTestId("strip-cut").last().click(),
        () => page.getByRole("button", { name: "Flipbook", exact: true }).click(),
        () => page.locator(".batch-links button").nth(1).click(),
      ], KEY_OFFSET, there);
      assert.equal(await shownGap(), mine);
      await read();
      await gapButton(1).click(); // the same gap by another button is the same destination
      assert.notEqual(await shownGap(), mine);
      assert.equal(await notice().count(), 0);
    });

    test("another gap keeps the intent and the prompt of each gap, so it is shown at once and a reason about them stays", async () => {
      await start(3);
      await typeIntent();
      await clickMenu("workspace.arrange");
      await names(INTENT);
      await read();
      const mine = await shownGap();
      await gapButton(1).click();
      assert.notEqual(await shownGap(), mine, "at once");
      await names(INTENT);
      await gapButton(0).click();
      assert.equal(await intent().inputValue(), "she turns around");
      await clickMenu("workspace.arrange");
      assert.equal(await isOn("arrange"), true, "still the same again");
    });

    test("text typed while the Open dialog is up is saved before the other project opens", async () => {
      await start();
      const { folder } = await project();
      await showPrompt();
      await page.evaluate(() => {
        const g = globalThis as unknown as WithDriver & { __choose: (paths: string[]) => void };
        g.__komaDirectorMockDriver.stubOpenDialog(new Promise((resolve) => (g.__choose = resolve)));
      });
      await clickMenu("project.open");
      await prompt().fill("typed beside the dialog");
      await projectSwitch(page, "open", () =>
        page.evaluate((f) => (globalThis as unknown as { __choose: (paths: string[]) => void }).__choose([f]), other));
      await shows(path.basename(other));
      const { project: saved } = await call(env.client.api.POST("/project/open", { body: { folder } }));
      assert.equal(saved.gaps[0]?.prompt.text, "typed beside the dialog");
    });

    test("an empty project opened by another client while text waits is shown in Arrange", async () => {
      await start();
      await showPrompt();
      const { release, asked } = await hold(PROMPTS);
      try {
        await prompt().fill("slow disk");
        await clickMenu("workspace.timeline");
        await asked;
        await call(env.client.api.POST("/project/untitled"));
        await shows(/^Untitled$/);
        await onWorkspace("arrange");
      } finally {
        await unrouteAndWait(page, release);
      }
      await settle();
      assert.equal(await isOn("arrange"), true);
    });

    for (const [way, command, sends, gone] of [
      ["New", "project.new", "untitled", () => page.waitForFunction(() => document.querySelectorAll("[data-testid=gap-select]").length === 0)],
      ["Close", "project.close", "close", noProject],
    ] as const) {
      test(`Untitled: ${way} asks its question once, naming the intent`, async () => {
        await startUntitled();
        await typeIntent();
        await clickMenu(command);
        await question().getByTestId("close-untitled-unapplied").filter({ hasText: `Not applied yet, so not saved: ${INTENT}.` }).waitFor();
        assert.equal(await notice().count(), 0, "not stopped before the question as well");
        await question().getByRole("button", { name: "Cancel" }).click();
        assert.equal(await intent().inputValue(), "she turns around");
        await clickMenu(command);
        await projectSwitch(page, sends, () => question().getByRole("button", { name: "Don't save" }).click());
        await gone();
        assert.equal(await question().count(), 0, "asked once");
      });
    }

    test("Untitled: the question names nothing when nothing is left", async () => {
      await startUntitled();
      await clickMenu("project.close");
      await question().waitFor();
      assert.equal(await page.getByTestId("close-untitled-unapplied").count(), 0);
      await question().getByRole("button", { name: "Cancel" }).click();
    });

    test("Untitled: Open stops and names the intent, and Reopen Untitled does the same", async () => {
      await startUntitled();
      await typeIntent();
      await stubOpen(other);
      await clickMenu("project.open");
      await names(INTENT);
      await read();
      await projectSwitch(page, "open", () => clickMenu("project.open"));
      await shows(path.basename(other));
      await page.getByTestId("shelved-untitled-notice").waitFor();
      await showFill();
      await typeIntent();
      await page.getByTestId("reopen-shelved-untitled").click();
      await names(INTENT);
      await read();
      await projectSwitch(page, "open", () => page.getByTestId("reopen-shelved-untitled").click());
      await shows(/^Untitled$/);
    });

    test("Untitled: closing the window leaves naming the intent to the question; after Save as it stops", async () => {
      await startUntitled();
      await typeIntent();
      const first = await closeWindow();
      assert.deepEqual([first.proceed, first.unapplied], [true, [INTENT]]);
      // The shell saves the project itself, then asks the page again.
      const { folder } = await project();
      const target = path.join(env.work, `copy-${(count += 1)}`);
      await call(env.client.api.POST("/project/save-as", { body: { folder, target } }));
      assert.equal((await closeWindow(true)).proceed, false);
      await names(INTENT);
      await says(/^The project was saved to its new folder\. Not applied yet/);
      assert.equal(await intent().inputValue(), "she turns around");
      await read();
      assert.equal((await closeWindow()).proceed, true);
    });

    /** Each draft's own button, what it asks the core, and a way out that would drop the draft. */
    const splitsUrl = "**/pages/*/splits";
    const applies: Record<string, { url: string; apply: () => Promise<void>; go: () => Promise<void>; gone: () => Promise<unknown> }> = {
      splits: {
        url: splitsUrl, apply: () => page.getByTestId("apply-splits").click(),
        go: () => page.getByTestId("back-to-grid").click(), gone: () => page.getByTestId("cut-count").waitFor({ timeout: 5_000 }),
      },
      "key offset": {
        url: "**/keys/*/time", apply: () => page.getByTestId("key-offset-apply").click(),
        go: () => gapButton(1).click(), gone: () => page.getByTestId("gap-row").nth(1).and(page.locator("[data-active=true]")).waitFor({ timeout: 5_000 }),
      },
      mask: {
        url: "**/gaps/*/*/mask", apply: () => page.getByTestId("mask-regenerate").click(),
        go: () => clickMenu("workspace.arrange"), gone: () => onWorkspace("arrange"),
      },
      intent: {
        url: "**/gaps/*/*/intent", apply: () => page.getByRole("button", { name: "Save intent" }).click(),
        go: () => clickMenu("workspace.timeline"), gone: () => onWorkspace("timeline"),
      },
    };
    /** The splits are locked while the core applies them, but not for longer than leaving waits. */
    const splitsOpenAgain = () =>
      page.getByTestId("applying-status").filter({ hasText: "You can edit the splits again" }).waitFor({ timeout: 10_000 });
    for (const [what, { url, apply, go, gone }] of Object.entries(applies)) {
      test(`${what}: leaving while it is being applied waits for the core, then goes on`, async () => {
        const { make, there } = drafts[what]!;
        await make();
        const { release, asked } = await hold(url);
        try {
          await apply();
          await asked;
          await go();
          await settle();
          assert.equal(await there(), true, "not dropped before the core has it");
          assert.equal(await page.locator("[data-testid=save-notice][data-kind=failed]").count(), 0, "it is applied already");
          release();
          await gone();
          await notice().waitFor({ state: "detached", timeout: 2_000 });
        } finally {
          await unrouteAndWait(page, release);
        }
      });
    }

    test("splits edited on after Apply are named once the core has the others, and keep their cuts", async () => {
      await drafts.splits!.make();
      const { release, asked } = await hold(splitsUrl);
      try {
        await applies.splits!.apply();
        await asked;
        assert.equal(await page.getByTestId("add-split").isDisabled(), true);
        await splitsOpenAgain();
        await page.getByTestId("add-split").click();
        await applies.splits!.go();
      } finally {
        await unrouteAndWait(page, release);
      }
      await names(SPLITS);
      assert.equal(await page.getByTestId("split-polygon").count(), 2);
      const [applied] = (await project()).project.pages[0]!.splits;
      assert.ok(applied?.cutId);
      await applies.splits!.apply();
      await notice().waitFor({ state: "detached", timeout: 5_000 }); // it is about nothing any more
      const { splits } = (await project()).project.pages[0]!;
      assert.equal(splits.length, 2);
      assert.equal(splits[0]!.cutId, applied.cutId, "the cut of the first Apply is not made anew");
      await applies.splits!.go();
      await applies.splits!.gone();
    });

    for (const [way, change] of [
      ["running the segmentation again", async () => {
        const answered = page.waitForResponse("**/pages/*/splits/from-run", { timeout: 15_000 });
        await page.getByTestId("run-segment").click();
        await answered;
        await page.getByTestId("segmenting-status").waitFor({ state: "detached" });
      }],
      ["another client", async () => {
        await call(env.client.api.PUT("/pages/{page_id}/splits", {
          params: { path: { page_id: (await project()).project.pages[0]!.id } },
          body: { polygons: [[[1, 1], [9, 1], [9, 9], [1, 9]]], cutIds: [null] },
        }));
      }],
    ] as const) {
      test(`splits edited on after Apply are not laid over as many others saved later by ${way}`, async () => {
        await drafts.splits!.make();
        const { release, asked } = await hold(splitsUrl);
        try {
          await applies.splits!.apply();
          await asked;
          await splitsOpenAgain();
          await page.getByTestId("add-split").click();
        } finally {
          await unrouteAndWait(page, release);
        }
        const polygons = async () => (await project()).project.pages[0]!.splits.map((s) => s.polygon);
        /** Until the page shows as many splits as `count` and nothing is being applied. */
        const shows = (count: number, button: RegExp) => Promise.all([
          page.waitForFunction((n) => document.querySelectorAll("[data-testid=split-polygon]").length === n, count, { timeout: 5_000 }),
          page.getByTestId("apply-splits").filter({ hasText: button }).waitFor({ timeout: 5_000 }),
        ]);
        await shows(2, /^Apply splits\*$/);
        const applied = await polygons();
        await change();
        const later = await polygons();
        assert.equal(later.length, applied.length, "as many as were sent, so the number tells nothing");
        assert.notDeepEqual(later, applied);
        // The edits stay until the user chooses, and cannot be applied before that.
        await page.getByTestId("saved-splits-changed").waitFor({ timeout: 5_000 });
        assert.equal(await page.getByTestId("split-polygon").count(), 2);
        assert.equal(await page.getByTestId("apply-splits").isDisabled(), true);
        await page.getByRole("button", { name: "Take the saved ones" }).click();
        await shows(later.length, /^Apply splits$/);
        await applies.splits!.apply();
        await applies.splits!.go();
        await applies.splits!.gone();
        assert.deepEqual(await polygons(), later, "Apply does not bring the old edits back");
      });
    }

    for (const what of ["splits", "key offset"]) {
      test(`${what}: an apply the core refuses stops with the reason and keeps the draft`, async () => {
        const { make, there, label } = drafts[what]!;
        const { url, apply, go, gone } = applies[what]!;
        await make();
        await page.route(url, async (route) => {
          await page.waitForTimeout(300);
          await route.fulfill({
            status: 500, contentType: "application/json", headers: { "Access-Control-Allow-Origin": env.origin },
            body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
          });
        });
        await apply();
        await go();
        await says(`Not saved: No space left on device. Still only on screen: ${label}. Do it again to leave without saving it.`);
        assert.equal(await there(), true);
        await read();
        await go();
        await gone();
      });
    }

    test("key offsets are kept per key: Move applies one, the others are named, and none goes over a newer one", async () => {
      await drafts["key offset"]!.make();
      const [k1, k2] = (await project()).project.keys.map((key) => key.id);
      const offset = page.getByTestId("key-offset-input");
      const moveButton = page.getByTestId("key-offset-apply");
      const choose = (id: string) => page.locator(`[data-testid=key-marker][data-key="${id}"]`).focus();
      const at = (id: string, frames: number) =>
        page.locator(`[data-testid=key-marker][data-key="${id}"][aria-valuenow="${frames}"]`).waitFor({ timeout: 5_000 });
      const times = async () => (await project()).project.keys.slice(0, 2).map((key) => key.timeFrames);
      const moveElsewhere = (id: string, timeFrames: number) =>
        call(env.client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: id } }, body: { timeFrames } }));
      await offset.fill("4");
      await choose(k2!);
      const farthest = (await offset.getAttribute("max"))!;
      await offset.fill(farthest);
      await choose(k1!);
      assert.equal(await offset.inputValue(), "4", "typing for the second key leaves the first alone");
      await gapButton(1).click();
      await names(`the offsets of keys ${k1} and ${k2} (Move)`);
      assert.deepEqual(await times(), [3, 3], "nothing is applied");

      // Move while the first key is typed on: only what was sent is applied, and the rest stays typed.
      const { release, asked } = await hold("**/keys/*/time");
      try {
        await moveButton.click();
        await asked;
        await offset.fill("5");
      } finally {
        await unrouteAndWait(page, release);
      }
      await at(k1!, 4);
      await page.locator("[data-testid=key-offset-apply]:enabled").waitFor();
      assert.equal(await offset.inputValue(), "5");
      assert.deepEqual(await times(), [4, 3]);
      await choose(k2!);
      assert.equal(await offset.inputValue(), farthest);
      assert.equal(Number(await offset.getAttribute("max")), Number(farthest) - 1, "the first key's Move left less room");
      assert.equal(await moveButton.isDisabled(), true, "it does not fit any more: neither moved elsewhere nor dropped");

      // Moved elsewhere: what was typed over the old offset stays, but does not go over the new one by itself.
      await moveElsewhere(k1!, 6);
      await at(k1!, 6);
      await choose(k1!);
      assert.equal(await offset.inputValue(), "5");
      assert.equal(await moveButton.isDisabled(), true);
      await gapButton(1).click();
      await names(`the offsets of keys ${k1} and ${k2} (Move)`);
      await page.getByRole("button", { name: "Take the saved one" }).click();
      assert.equal(await offset.inputValue(), "6");
      await gapButton(1).click();
      await names(KEY_OFFSET);
      await choose(k2!);
      assert.equal(await offset.inputValue(), farthest, "the second key's is the one left");
    });

    test("suggested steps are kept with their gap and their description, and stop a workspace switch", async () => {
      await start(3);
      const suggested = page.getByLabel(/^Suggested step 1/);
      const suggest = async (description: string) => {
        await intent().fill(description);
        await page.getByRole("button", { name: "Suggest steps" }).click();
      };
      await typeIntent("she turns around "); // Save intent takes the space at the end off
      await suggest("she turns around ");
      await suggested.fill("she stops first");
      await gapButton(1).click();
      assert.equal(await suggested.count(), 0, "at once, and not shown for another gap");
      await suggest("he looks up");
      await gapButton(0).click(); // while the plugin still works on the other gap
      assert.equal(await suggested.inputValue(), "she stops first");
      await page.getByTestId("fill-advanced-toggle").click();
      await page.getByTestId("fill-advanced-toggle").click();
      assert.equal(await suggested.inputValue(), "she stops first", "Advanced does not drop them either");
      await gapButton(1).click();
      await suggested.waitFor({ timeout: 10_000 });
      await intent().fill(""); // another description: these are void
      assert.equal(await suggested.count(), 0);
      await gapButton(0).click();
      await page.getByRole("button", { name: "Save intent" }).click();
      await page.locator("[data-testid=intent-card] button:disabled").filter({ hasText: "Save intent" }).waitFor();
      await clickMenu("workspace.arrange");
      await names(SUGGESTIONS);
      assert.equal(await suggested.inputValue(), "she stops first");
      // The description they were made for is replaced elsewhere: an edited suggestion stays with a question.
      const [cutA, cutB] = (await project()).project.cuts;
      await call(env.client.api.PUT("/gaps/{after}/{before}/intent", {
        params: { path: { after: cutA!.id, before: cutB!.id } },
        body: { intent: { description: "they leave", steps: [], camera: "", keep: [], avoid: [] }, keyIds: [] },
      }));
      const changed = page.getByTestId("saved-description-changed");
      await changed.waitFor({ timeout: 5_000 });
      assert.equal(await suggested.inputValue(), "she stops first");
      await changed.getByRole("button", { name: "Drop it" }).click();
      await suggested.waitFor({ state: "detached", timeout: 5_000 });
      await notice().waitFor({ state: "detached", timeout: 5_000 });
      await clickMenu("workspace.arrange");
      await onWorkspace("arrange");
    });

    test("suggested steps stop a workspace switch also in the moment their intent is saved", async () => {
      await start();
      await typeIntent();
      await page.getByRole("button", { name: "Suggest steps" }).click();
      const suggested = page.getByLabel(/^Suggested step 1/);
      await suggested.fill("she stops first");
      // That moment lies between the core's answer, which takes the saved draft away, and the page's next timer, which
      // gives the components the saved project. Save intent is off from the request on, Generate only until the
      // answer: both are so for the first time when the draft goes, and an observer runs before any timer.
      await page.evaluate(() => {
        const card = document.querySelector("[data-testid=intent-card]")!;
        const save = [...card.querySelectorAll("button")].find((b) => b.textContent === "Save intent")!;
        const generate = document.querySelector<HTMLButtonElement>("[data-testid=generate-btn]")!;
        new MutationObserver((_, observer) => {
          if (!save.disabled || generate.disabled) return;
          observer.disconnect();
          (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu("workspace.arrange");
        }).observe(document.body, { subtree: true, attributeFilter: ["disabled"] });
      });
      const said: string[] = [];
      const listen = (message: ConsoleMessage) => said.push(message.text());
      page.on("console", listen);
      await page.getByRole("button", { name: "Save intent" }).click();
      await names(SUGGESTIONS);
      page.off("console", listen);
      assert.deepEqual(said.filter((text) => text.startsWith("leave: ")), ["leave: workspace stopped: something is not saved or applied"],
        "asked for in that moment: before it, the switch would wait for the save");
      assert.equal(await isOn("fill"), true);
      assert.equal(await suggested.inputValue(), "she stops first");
      assert.equal(await intent().inputValue(), "she turns around");
    });

    test("splits the core never applies: leaving for the grid again gets out, and Apply works when the page is opened again", async () => {
      await drafts.splits!.make();
      const { release, asked } = await hold(splitsUrl);
      try {
        await applies.splits!.apply();
        await asked;
        await applies.splits!.go();
        await says(/^Not saved: The core did not answer in time\./);
        assert.equal(await page.getByTestId("apply-splits").isDisabled(), true, "not a second Apply beside the first");
        await read();
        await applies.splits!.go();
        await applies.splits!.gone();
        await page.getByTestId("open-page-view").click();
        await page.locator("[data-testid=apply-splits]:enabled").waitFor({ timeout: 5_000 });
        assert.equal(await page.getByTestId("applying-status").count(), 0);
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.waitForFunction(() => document.querySelectorAll("[data-testid=split-polygon]").length === 1, null, { timeout: 5_000 });
    });

    /** Leaves the page view for the grid while an Apply has no answer: stopped once, then it goes. */
    const leaveUnanswered = async () => {
      await applies.splits!.go();
      await says(/^Not saved: The core did not answer in time\./);
      await read();
      await applies.splits!.go();
      await applies.splits!.gone();
    };
    const polygonsShown = (count: number) =>
      page.waitForFunction((n) => document.querySelectorAll("[data-testid=split-polygon]").length === n, count, { timeout: 5_000 });

    test("splits applied again on the page opened again stay on screen when the first Apply takes a cut of theirs away", async () => {
      await drafts.splits!.make();
      await applies.splits!.apply();
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 10_000 });
      const gates = [0, 1].map(() => {
        let release!: () => void;
        const opened = new Promise<void>((resolve) => (release = resolve));
        activeReleasers.push(release);
        return { release, opened };
      });
      let requests = 0;
      await page.route(splitsUrl, async (route) => {
        await gates[(requests += 1) - 1]?.opened;
        await route.continue();
      });
      const answer = (status: number) =>
        page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/splits") && response.status() === status, { timeout: 10_000 });
      const press = async () => {
        const asked = page.waitForRequest(splitsUrl, { timeout: 10_000 });
        await applies.splits!.apply();
        await asked;
      };
      try {
        // The first Apply puts a new cut in place of the saved one, and is not answered.
        await page.getByTestId("add-split").click();
        await page.locator("[data-testid=split-list-item][data-split-index='0']").click();
        await page.getByTestId("delete-split").click();
        await polygonsShown(1);
        await press();
        await leaveUnanswered();
        await page.getByTestId("open-page-view").click();
        await polygonsShown(1);
        // Edited on what is still saved, and applied before the first one is through.
        await page.getByTestId("add-split").click();
        await press();
        const first = answer(200);
        gates[0]!.release();
        await first;
        await page.getByTestId("saved-splits-changed").waitFor({ timeout: 5_000 });
        assert.equal(await page.getByTestId("split-polygon").count(), 2, "still shown while they wait");
        const refused = answer(409);
        gates[1]!.release();
        await refused;
        await page.getByTestId("split-error").filter({ hasText: "The splits were not applied because the saved splits changed first." }).waitFor({ timeout: 5_000 });
        assert.equal(await page.getByTestId("split-polygon").count(), 2, "and after the core refused them");
        await page.getByRole("button", { name: "Keep mine" }).click();
        const saved = answer(200);
        await applies.splits!.apply();
        await saved;
      } finally {
        await unrouteAndWait(page, gates.map(({ release }) => release));
      }
      assert.equal((await project()).project.pages[0]!.splits.length, 2);
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 10_000 });
    });

    test("two Applies for the same page that reach the core in the other order keep the newer splits (point 7)", async () => {
      await drafts.splits!.make();
      await applies.splits!.apply();
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 10_000 });
      const gates = [0, 1].map(() => {
        let release!: () => void;
        const opened = new Promise<void>((resolve) => (release = resolve));
        activeReleasers.push(release);
        return { release, opened };
      });
      let requests = 0;
      await page.route(splitsUrl, async (route) => {
        await gates[(requests += 1) - 1]?.opened;
        await route.continue();
      });
      const answer = (status: number) =>
        page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/splits") && response.status() === status, { timeout: 10_000 });
      const press = async () => {
        const asked = page.waitForRequest(splitsUrl, { timeout: 10_000 });
        await applies.splits!.apply();
        await asked;
      };
      try {
        // Older Apply: 2 splits, held in flight.
        await page.getByTestId("add-split").click();
        await polygonsShown(2);
        await press();
        await leaveUnanswered();
        await page.getByTestId("open-page-view").click();
        await polygonsShown(1);
        // Newer Apply: 3 splits, made from the same saved state and held in flight.
        await page.getByTestId("add-split").click();
        await page.getByTestId("add-split").click();
        await polygonsShown(3);
        await press();
        // Let the newer Apply reach the core first, then the older one second.
        const newer = answer(200);
        gates[1]!.release();
        await newer;
        const olderRefused = answer(409);
        gates[0]!.release();
        await olderRefused;
      } finally {
        await unrouteAndWait(page, gates.map(({ release }) => release));
      }
      assert.equal((await project()).project.pages[0]!.splits.length, 3, "the newer splits were not replaced by the older Apply");
      await polygonsShown(3);
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 10_000 });
    });

    test("an Apply whose answer is lost and pressed again before the new state shows makes no cut twice (point 10)", async () => {
      await drafts.splits!.make();
      let releaseProject!: () => void;
      const projectGate = new Promise<void>((resolve) => (releaseProject = resolve));
      activeReleasers.push(releaseProject);
      await page.route("**/project", async (route) => {
        if (route.request().method() === "GET") await projectGate;
        await route.continue();
      });
      await page.route(splitsUrl, async (route) => {
        await fetchRoute(route); // the core applies the split
        await route.abort("connectionreset"); // the browser loses the answer
      }, { times: 1 });
      let firstCutId: string;
      let cutsAfterFirst: number;
      try {
        const lost = page.waitForEvent("requestfailed", { predicate: (request) => request.url().endsWith("/splits"), timeout: 10_000 });
        await applies.splits!.apply();
        await lost;
        await page.getByTestId("split-error").waitFor({ timeout: 5_000 });
        await page.locator("[data-testid=apply-splits]:enabled").waitFor({ timeout: 5_000 });
        const afterFirst = await project();
        assert.equal(afterFirst.project.pages[0]!.splits.length, 1);
        firstCutId = afterFirst.project.pages[0]!.splits[0]!.cutId ?? "";
        cutsAfterFirst = afterFirst.project.cuts.length;
        assert.ok(firstCutId, "the core already created the cut");
        // Before the held GET /project shows the new state, the user presses Apply again.
        const second = page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/splits") && response.status() === 200, { timeout: 10_000 });
        await applies.splits!.apply();
        await second;
        await page.getByTestId("split-list-item").first().filter({ hasText: firstCutId }).waitFor({ timeout: 5_000 });
        await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 5_000 });
        assert.equal(await page.getByTestId("split-error").count(), 0);
        assert.equal(await page.getByTestId("saved-splits-changed").count(), 0);
      } finally {
        await unrouteAndWait(page, releaseProject);
      }
      const now = await project();
      assert.equal(now.project.pages[0]!.splits.length, 1);
      assert.equal(now.project.pages[0]!.splits[0]!.cutId, firstCutId, "the cut was not made a second time");
      assert.equal(now.project.cuts.length, cutsAfterFirst);
    });

    test("splits edited on after an Apply whose answer is lost go on top of what it saved, without a question", async () => {
      await drafts.splits!.make();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      activeReleasers.push(release);
      await page.route(splitsUrl, async (route) => {
        await gate;
        await fetchRoute(route); // the core applies them
        await route.abort("connectionreset");
      }, { times: 1 });
      try {
        const asked = page.waitForRequest(splitsUrl, { timeout: 10_000 });
        await applies.splits!.apply();
        await asked;
        await splitsOpenAgain();
        await page.getByTestId("add-split").click();
        const lost = page.waitForEvent("requestfailed", { predicate: (request) => request.url().endsWith("/splits"), timeout: 10_000 });
        release();
        await lost;
      } finally {
        await unrouteAndWait(page, release);
      }
      const [applied] = (await project()).project.pages[0]!.splits;
      assert.ok(applied?.cutId, "the core has the first split");
      await page.getByTestId("split-list-item").first().filter({ hasText: applied.cutId }).waitFor({ timeout: 5_000 });
      assert.equal(await page.getByTestId("saved-splits-changed").count(), 0);
      assert.equal(await page.getByTestId("split-polygon").count(), 2, "the one added since stays");
      await page.locator("[data-testid=apply-splits]:enabled").filter({ hasText: /^Apply splits\*$/ }).waitFor({ timeout: 5_000 });
      await page.getByTestId("split-error").waitFor({ state: "detached", timeout: 5_000 }); // the core has them after all
      await applies.splits!.apply();
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 10_000 });
      const { splits } = (await project()).project.pages[0]!;
      assert.equal(splits.length, 2);
      assert.equal(splits[0]!.cutId, applied.cutId, "its cut is not made anew");
    });

    test("another page can be applied while an Apply waits, and a late error shows only at its own page", async () => {
      await drafts.splits!.make();
      const [file] = await writeImages(path.join(env.work, `page-${(count += 1)}`), 1, "second");
      await call(env.client.api.POST("/pages/import", { body: { path: file! } }));
      const pages = page.getByTestId("page-select");
      await pages.waitFor();
      const [first, second] = (await project()).project.pages.map((p) => p.id);
      const firstUrl = `**/pages/${first}/splits`;
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      activeReleasers.push(release);
      await page.route(firstUrl, async (route) => {
        await gate;
        await route.fulfill({
          status: 500, contentType: "application/json", headers: { "Access-Control-Allow-Origin": env.origin },
          body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
        });
      }, { times: 1 });
      try {
        const asked = page.waitForRequest(firstUrl, { timeout: 10_000 });
        await applies.splits!.apply();
        await asked;
        await pages.selectOption(second!);
        await says(/^Not saved: The core did not answer in time\./);
        await read();
        await pages.selectOption(second!);
        await polygonsShown(0); // asked again, the move still waits up to 1 s for the answer
        await page.getByTestId("add-split").click();
        await page.locator("[data-testid=apply-splits]:enabled").filter({ hasText: /^Apply splits\*$/ }).waitFor({ timeout: 5_000 });
        const saved = page.waitForResponse((response) => response.url().endsWith(`/pages/${second}/splits`) && response.status() === 200, { timeout: 10_000 });
        await applies.splits!.apply();
        await saved;
        await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor({ timeout: 5_000 });
        // Back on the first page, its Apply is still under way: not a second one beside it, and the page says why.
        await pages.selectOption(first!);
        await polygonsShown(0);
        await page.locator("[data-testid=apply-splits]:disabled").filter({ hasText: "Applying…" }).waitFor({ timeout: 5_000 });
        await page.getByTestId("applying-status").filter({ hasText: "Apply works again once it has" }).waitFor({ timeout: 5_000 });
        await pages.selectOption(second!);
        await polygonsShown(1);
        assert.equal(await page.getByTestId("applying-status").count(), 0, "nothing of this page waits");
        const late = page.waitForResponse((response) => response.url().endsWith(`/pages/${first}/splits`) && response.status() === 500, { timeout: 10_000 });
        release();
        await late;
      } finally {
        await unrouteAndWait(page, release);
      }
      const error = page.getByTestId("split-error");
      await pages.selectOption(first!);
      await error.filter({ hasText: "No space left on device" }).waitFor({ timeout: 5_000 });
      await page.locator("[data-testid=apply-splits]:enabled").waitFor({ timeout: 5_000 });
      await pages.selectOption(second!);
      await polygonsShown(1);
      assert.equal(await error.count(), 0, "it is not about this page");
    });

    test("splits the core takes too long to apply: the notice says so, and goes once the answer is there", async () => {
      await drafts.splits!.make();
      const { release } = await hold(splitsUrl);
      try {
        await applies.splits!.apply();
        await applies.splits!.go();
        await says(/^Not saved: The core did not answer in time\. Still only on screen: the page splits/);
        assert.equal(await drafts.splits!.there(), true);
      } finally {
        await unrouteAndWait(page, release);
      }
      await notice().waitFor({ state: "detached", timeout: 5_000 });
      await applies.splits!.go();
      await applies.splits!.gone();
    });
  });
}

for (const name of browserNames) {
  describe(`leaving with something not applied (${name})`, { concurrency: PARTS }, () => {
    for (let part = 0; part < PARTS; part += 1) definePart(name, part);
  });
}
