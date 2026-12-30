// Text being typed when its field goes away, in Chromium and WebKit with the mock shell: a workspace
// switch, New, Open and Close save the gap prompt and the timeline length first, stop with the reason when that
// fails, and let the user out when they ask again. Quitting the app is tested in shell-electron/test/close-typed.test.ts.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test as nodeTest } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectSwitch, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type Driver = { dropFiles(paths: string[]): void; stubOpenDialog(paths: string[] | null): void; clickMenu(command: string): void; closeWindow(): Promise<{ proceed: boolean }> };
type WithDriver = { __komaDirectorMockDriver: Driver };

const PROMPTS = "**/gaps/*/*/prompt";
const LENGTHS = "**/timeline/items/*";
const SETTINGS = "**/settings/values/*";
/** A held Ctrl+1 repeats: asking again counts only this long after the reason came up (`AGAIN_AFTER_MS`). */
const AGAIN_AFTER_MS = 1_000;

/**
 * The tests are dealt out to this many parts that run side by side, each with a core and a page of its own (as in
 * leave-unapplied.test.ts): most of a test here is waiting, 1 s before asking again counts and 8 s for a core that
 * does not answer.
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
    afterEach(saveOnFailure(() => page, `leave-typed (${name}, ${part + 1})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      other = (await call(env.client.api.GET("/project"))).folder;
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const clickMenu = (command: string) =>
      page.evaluate((c) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c), command);
    const stubOpen = (folder: string) =>
      page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog([f]), folder);
    const prompt = () => page.getByTestId("gap-prompt");
    const frames = () => page.getByLabel("Duration in frames");
    const notice = () => page.getByTestId("save-notice");
    const says = (kind: "info" | "failed", text: string | RegExp) =>
      page.locator(`[data-testid=save-notice][data-kind=${kind}]`).filter({ hasText: text }).waitFor({ timeout: 10_000 });
    const onWorkspace = (id: string) => page.locator(`[data-testid=workspace-${id}][aria-pressed=true]`).waitFor({ timeout: 5_000 });
    const showPrompt = async () => {
      await clickMenu("workspace.fill");
      await page.getByTestId("fill-workspace").waitFor();
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      await prompt().waitFor();
    };
    const showLength = async () => {
      await clickMenu("workspace.timeline");
      await page.locator(".timeline-clip button").first().click();
      await frames().waitFor();
    };
    /** A new saved project with two cuts; answers its folder. */
    const start = async () => {
      await projectWithCuts(env, 2);
      const { folder } = await call(env.client.api.GET("/project"));
      await page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor();
      await clickMenu("workspace.fill");
      // New, Open and Close ask about the gap's classification while it runs, instead of going on.
      await settleShownGap(env, page);
      return folder;
    };
    const onDisk = async (folder: string) => {
      const { gaps, timeline } = JSON.parse(await readFile(path.join(folder, "project.json"), "utf-8")) as {
        gaps: { prompt: { text: string } }[]; timeline: { durationFrames: number }[];
      };
      return { prompt: gaps[0]?.prompt.text ?? "", length: timeline[0]?.durationFrames };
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
      const asked = page.waitForRequest(url, { timeout: 10_000 });
      asked.catch(() => undefined); // not every test sends one
      await page.route(url, async (route) => {
        await gate;
        await route.continue();
      });
      return { release, asked };
    };

    const noProject = () => page.getByTestId("no-project").waitFor({ timeout: 10_000 });
    const isUntitled = () => page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 10_000 });
    const isOther = () => page.getByTestId("project-name").filter({ hasText: path.basename(other) }).waitFor({ timeout: 10_000 });
    /** Every way out of the field that gives it no blur, with how to tell that it happened. */
    const ways: Record<string, { go: () => Promise<void>; there: () => Promise<void>; sends?: "untitled" | "open" | "close" }> = {
      "menu Arrange": { go: () => clickMenu("workspace.arrange"), there: () => onWorkspace("arrange") },
      "menu New": { sends: "untitled", go: () => clickMenu("project.new"), there: isUntitled },
      "menu Open": { sends: "open", go: async () => { await stubOpen(other); await clickMenu("project.open"); }, there: isOther },
      "menu Close": { sends: "close", go: () => clickMenu("project.close"), there: noProject },
    };
    const buttons: typeof ways = {
      "Arrange button": { go: () => page.getByTestId("workspace-arrange").click(), there: () => onWorkspace("arrange") },
      "New button": { sends: "untitled", go: () => page.getByRole("button", { name: "New…", exact: true }).click(), there: isUntitled },
      "Close button": { sends: "close", go: () => page.getByRole("button", { name: "Close", exact: true }).click(), there: noProject },
    };

    for (const [way, { go, there, sends }] of Object.entries({ ...ways, ...buttons })) {
      /** The way out when nothing stops it, to its end. */
      const leave = async () => {
        await (sends ? projectSwitch(page, sends, go) : go());
        await there();
      };
      test(`${way}: the prompt being typed is saved`, async () => {
        const folder = await start();
        await showPrompt();
        await prompt().fill(`typed, then ${way}`);
        await leave();
        assert.equal((await onDisk(folder)).prompt, `typed, then ${way}`);
        assert.equal(await notice().count(), 0, "nothing to say");
      });

      test(`${way}: the length being typed is saved`, async () => {
        const folder = await start();
        await showLength();
        await frames().fill("37");
        await leave();
        assert.equal((await onDisk(folder)).length, 37);
      });

      test(`${way}: a refused prompt stops it with the reason; asked again it goes on`, async () => {
        const folder = await start();
        await showPrompt();
        await refuse(PROMPTS);
        try {
          await prompt().fill("no room for this");
          await go();
          await says("failed", /^Not saved: No space left on device/);
          assert.equal(await prompt().inputValue(), "no room for this", "the text stays in its field");
          assert.equal((await call(env.client.api.GET("/project"))).folder, folder, "the project stays open");
          await page.waitForTimeout(AGAIN_AFTER_MS + 100);
          await leave();
          assert.equal(await notice().count(), 0, "the reason goes with the text");
        } finally {
          await unrouteAndWait(page);
        }
      });
    }

    test("a workspace switch waits for a late answer, and is not lost", async () => {
      const folder = await start();
      await showPrompt();
      const { release, asked } = await hold(PROMPTS);
      try {
        await prompt().fill("slow disk");
        await clickMenu("workspace.arrange");
        await asked;
        await says("info", "Saving…");
        assert.equal(await prompt().inputValue(), "slow disk");
        // Typed on while it waits: that is saved too. The last workspace asked for is the one shown.
        await prompt().press("End");
        await page.keyboard.type(", still");
        await clickMenu("workspace.timeline");
        release();
        await onWorkspace("timeline");
        assert.equal((await onDisk(folder)).prompt, "slow disk, still");
        assert.equal(await notice().count(), 0);
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("a core that does not answer stops the switch after a while; asked again it goes on", async () => {
      await start();
      await showPrompt();
      const { release } = await hold(PROMPTS);
      try {
        await prompt().fill("never answered");
        await clickMenu("workspace.arrange");
        await says("failed", /^Not saved: The core did not answer in time\./);
        assert.equal(await prompt().inputValue(), "never answered");
        await page.waitForTimeout(AGAIN_AFTER_MS + 100);
        await clickMenu("workspace.arrange");
        await onWorkspace("arrange");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("a refused length stops the switch too, and is saved once there is room", async () => {
      const folder = await start();
      await showLength();
      await refuse(LENGTHS);
      try {
        await frames().fill("41");
        await clickMenu("workspace.fill");
        await says("failed", /^Not saved: No space left on device/);
        assert.equal(await frames().inputValue(), "41");
      } finally {
        await unrouteAndWait(page);
      }
      await clickMenu("workspace.fill");
      await onWorkspace("fill");
      assert.equal((await onDisk(folder)).length, 41);
    });

    test("text typed after the reason is not given up by asking again; a held key gives up nothing", async () => {
      await start();
      await showPrompt();
      await refuse(PROMPTS);
      try {
        await prompt().fill("first");
        await clickMenu("workspace.arrange");
        await says("failed", "No space left on device");
        await clickMenu("workspace.arrange"); // the repeat of a held key
        await page.waitForTimeout(AGAIN_AFTER_MS + 100);
        assert.equal(await prompt().inputValue(), "first");
        await prompt().fill("first and more");
        await clickMenu("workspace.arrange");
        await page.waitForTimeout(500); // long enough for a wrong switch
        await says("failed", "No space left on device");
        assert.equal(await prompt().inputValue(), "first and more");
      } finally {
        await unrouteAndWait(page);
      }
      await clickMenu("workspace.arrange");
      await onWorkspace("arrange");
    });

    test("a file drop switches after saving too, and never gives up text that cannot be saved", async () => {
      const folder = await start();
      const files = await writeImages(path.join(env.work, "dropped"), 1);
      // Track each POST /cuts/import whose JSON body the page has consumed and finished handling (`importing: false`).
      await page.evaluate(() => {
        const hook = { active: true, count: 0, origJson: Response.prototype.json };
        const w = window as unknown as { __importHook?: typeof hook };
        w.__importHook = hook;
        Response.prototype.json = async function (this: Response) {
          const data: unknown = await hook.origJson.call(this);
          if (hook.active && this.url && new URL(this.url, location.href).pathname.endsWith("/cuts/import")) {
            // Runs after the `mutateAsync` and `finally { importing: false }` microtasks drain.
            setTimeout(() => { if (hook.active) hook.count += 1; }, 0);
          }
          return data;
        };
      });
      // Each file drop starts POST /cuts/import and ignores further drops while importing is true.
      let cuts = 2;
      let drops = 0;
      const drop = async () => {
        const imported = page.waitForResponse((r) => r.request().method() === "POST" && r.url().endsWith("/cuts/import"));
        await page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.dropFiles(f), files);
        const resp = await imported;
        assert.equal(resp.status(), 200);
        const body = (await resp.json()) as { project: { project: { cuts: unknown[] } } };
        cuts += 1;
        drops += 1;
        assert.equal(body.project.project.cuts.length, cuts);
        await page.waitForFunction(
          (expected) => (window as unknown as { __importHook?: { count: number } }).__importHook?.count === expected,
          drops,
        );
      };
      try {
        await showLength();
        await refuse(LENGTHS);
        try {
          await frames().fill("43");
          for (let n = 0; n < 2; n += 1) {
            await drop();
            await says("failed", /^Not saved: No space left on device/);
            await page.waitForTimeout(AGAIN_AFTER_MS + 100);
            assert.equal(await frames().inputValue(), "43", `after drop ${n + 1}`);
          }
        } finally {
          await unrouteAndWait(page);
        }
        await drop();
        await onWorkspace("arrange");
        await page.getByTestId("cut-count").filter({ hasText: `${cuts} cuts` }).waitFor();
        assert.equal((await onDisk(folder)).length, 43);
      } finally {
        await page.evaluate(() => {
          const w = window as unknown as { __importHook?: { active: boolean; origJson: typeof Response.prototype.json } };
          if (w.__importHook) {
            w.__importHook.active = false;
            Response.prototype.json = w.__importHook.origJson;
            delete w.__importHook;
          }
        });
      }
    });

    for (const room of [true, false]) {
      test(`text typed while closing waits for a setting ${room ? "is saved first": "that cannot be saved stops the close"}`, async () => {
        const folder = await start();
        await showPrompt();
        const closeWindow = () => page.evaluate(() => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.closeWindow());
        const settings = await hold(SETTINGS);
        try {
          await page.getByTestId("assistant-indicator").click(); // whether the dock is open is a setting
          await settings.asked;
          let closed: boolean | undefined;
          const closing = closeWindow().then(({ proceed }) => (closed = proceed));
          closing.catch(() => undefined);
          await page.waitForTimeout(200); // the close is waiting now
          if (!room) await refuse(PROMPTS);
          await prompt().fill("typed while closing");
          assert.equal(closed, undefined, "the close still waits for the setting");
          assert.equal((await onDisk(folder)).prompt, "", "not saved yet");
          settings.release();
          // Before: the text was not looked at again, and the window closed without it.
          assert.equal(await closing, room);
          if (!room) {
            await says("failed", "No space left on device");
            await page.unroute(PROMPTS);
            assert.equal((await closeWindow()).proceed, true, "saved once there is room");
          }
          assert.equal((await onDisk(folder)).prompt, "typed while closing");
        } finally {
          await unrouteAndWait(page, settings.release);
        }
        await page.getByTestId("assistant-indicator").click();
      });
    }

    test("with nothing typed, a switch waits for nothing", async () => {
      await start();
      await showPrompt();
      const { release } = await hold("**/gaps/**");
      try {
        await clickMenu("workspace.arrange");
        assert.equal(await page.getByTestId("workspace-arrange").getAttribute("aria-pressed"), "true", "at once");
      } finally {
        await unrouteAndWait(page, release);
      }
    });
  });
}

for (const name of browserNames) {
  describe(`leaving a field while typing (${name})`, { concurrency: PARTS }, () => {
    for (let part = 0; part < PARTS; part += 1) definePart(name, part);
  });
}
