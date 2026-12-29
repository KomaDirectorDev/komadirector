// A project command chosen while another one is under way is not run, and says so, in Chromium and WebKit
// with the mock shell. The answer to the first command is held, so the second is always chosen in between.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, beforeEach, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, type ProjectSwitch, browserNames, openUi, projectSwitch, projectWithCuts, saveOnFailure, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type Driver = {
  stubOpenDialog(paths: string[] | null): void;
  stubSaveDialog(path: string | null): void;
  clickMenu(command: string, opening?: string): void;
  readonly logLines: readonly string[];
};
type WithDriver = { __komaDirectorMockDriver: Driver };

/** The requests of the project commands: what a test holds, and what must not be sent for a command not run. */
const SWITCHES = /\/project\/(open|close|untitled|save-as)$/;

for (const name of browserNames) {
  describe(`commands chosen while another is under way (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    /** Two saved projects: the one shown when a test starts, and the one it opens. */
    let first: string;
    let second: string;
    /** The project switches the page asked the core for, since the last `hold`. */
    let sent: string[] = [];
    /** Lets go what the last `hold` holds, also after a test that failed before it did. */
    let releaseHeld = () => {};
    afterEach(saveOnFailure(() => page, `command-not-run (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 1);
      first = (await call(env.client.api.GET("/project"))).folder;
      second = path.join(env.work, "second");
      await call(env.client.api.POST("/project/create", { body: { folder: second } }));
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await menu("workspace.arrange"); // shows the cuts, and starts no classification job as Fill does
      page.on("request", (request) => {
        const command = SWITCHES.exec(new URL(request.url()).pathname)?.[1];
        if (command && request.method() === "POST") sent.push(command);
      });
    });
    after(async () => {
      releaseHeld();
      await browser?.close();
      await env?.close();
    });
    beforeEach(async () => {
      await unrouteAndWait(page, releaseHeld);
      // By way of `second`: when a test ends on `first`, its name alone does not tell that the new opening is shown,
      // and the core rightly refuses a command for the old one (409).
      await call(env.client.api.POST("/project/open", { body: { folder: second } }));
      await shows(second);
      await call(env.client.api.POST("/project/open", { body: { folder: first } }));
      await shows(first);
      if (await stale().count()) {
        // It stays until the next command: an Open whose dialog is cancelled takes it away and changes nothing else.
        await page.evaluate(() => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog(null));
        await menu("project.open");
        await stale().waitFor({ state: "detached" });
      }
      if (await notRun().count()) await page.getByTestId("dismiss-command-not-run").click();
      await page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog([f]), second);
    });

    const menu = (command: string, opening?: string) =>
      page.evaluate(([c, o]) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c!, o), [command, opening]);
    const logged = () => page.evaluate(() => [...(globalThis as unknown as WithDriver).__komaDirectorMockDriver.logLines]);
    /** What the log says about commands not run, from line `from` on: `command, reason` each. */
    const loggedNotRun = async (from: number) =>
      (await logged()).slice(from).flatMap((line) => /project\.command-not-run \((.*)\)/.exec(line)?.[1] ?? []);
    /** What Save answers, and what is said when the project changed meanwhile: neither comes with `notRun` as well. */
    const saveSays = (text: string) => page.getByTestId("save-notice").filter({ hasText: text }).waitFor({ timeout: 5_000 });
    const stale = () => page.getByRole("alert").filter({ hasText: "The open project changed while this was asked. Nothing was saved or discarded." });
    const notRun = () => page.getByTestId("command-not-run");
    const says = (text: string) => notRun().filter({ hasText: text }).waitFor({ timeout: 5_000 });
    const named = (text: string | RegExp) => page.getByTestId("project-name").filter({ hasText: text }).waitFor({ timeout: 10_000 });
    const shows = (folder: string) => named(path.basename(folder));
    /** A new untitled project, once the page has finished New and the core takes changes again. */
    const startUntitled = async () => {
      await projectSwitch(page, "untitled", () => menu("project.new"));
      await named(/^Untitled$/);
    };
    const noProject = () => page.getByTestId("no-project").waitFor({ timeout: 10_000 });
    /** Puts a cut into the untitled project and waits until it is shown: the blank cut it starts with is no content. */
    const importOne = async (prefix: string) => {
      const [image] = await writeImages(path.join(env.work, prefix), 1, prefix);
      const { project: { project: { cuts } } } = await call(env.client.api.POST("/cuts/import", { body: { files: [image!] } }));
      await page.locator(`[data-testid=cut-cell][data-cut-id="${cuts.at(-1)!.id}"]`).filter({ hasText: prefix }).waitFor();
    };
    /** Longer than the UI needs to answer a click: used only to see that nothing more happens. */
    const settle = () => page.waitForTimeout(400);
    /** Holds the answer to the next project switch: `arrived` once the UI asked for it, `release` lets it go. */
    const hold = async () => {
      sent = [];
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      releaseHeld = release;
      const arrived = page.waitForRequest(SWITCHES, { timeout: 10_000 });
      arrived.catch(() => undefined);
      await page.route(SWITCHES, async (route) => {
        await gate;
        await route.continue();
      });
      return { release, arrived };
    };

    test("Close while Open is under way: not run, says why, logs it, and never closes the project opened", async () => {
      const lines = (await logged()).length;
      const open = await hold();
      await projectSwitch(page, "open", async () => {
        await menu("project.open");
        await open.arrived;
        await menu("project.close");
        await says("Close did not run: Open was still in progress.");
        open.release();
      });
      await shows(second);
      await settle();
      assert.deepEqual(sent, ["open"], "Close is not run later either: it was meant for the other project");
      await shows(second);
      // The project changed, but the user has not read the notice yet: it stays until dismissed or the next command.
      await says("Close did not run");
      const written = (await logged()).slice(lines).filter((line) => line.includes("project.command-not-run"));
      assert.equal(written.length, 1, written.join("\n"));
      assert.match(written[0]!, /\(project\.close, busy\)/);
      for (const folder of [first, second]) assert.ok(!written[0]!.includes(path.basename(folder)), "no project name or path is logged");
      await projectSwitch(page, "close", () => menu("project.close"));
      await noProject();
      assert.equal(await notRun().count(), 0, "the next command takes the notice away");
    });

    const commands: Record<string, { label: string; sends: ProjectSwitch; there: () => Promise<void> }> = {
      "project.new": { label: "New", sends: "untitled", there: () => named(/^Untitled$/) },
      "project.open": { label: "Open", sends: "open", there: () => shows(second) },
      "project.close": { label: "Close", sends: "close", there: noProject },
    };
    for (const [running, { label, sends, there }] of Object.entries(commands)) {
      test(`${label} under way: the other commands say they did not run`, async () => {
        const held = await hold();
        await projectSwitch(page, sends, async () => {
          await menu(running);
          await held.arrived;
          for (const [other, { label: asked }] of Object.entries(commands)) {
            if (other === running) continue;
            await menu(other);
            await says(`${asked} did not run: ${label} was still in progress.`);
          }
          await page.keyboard.press("Control+s");
          await says(`Save did not run: ${label} was still in progress.`);
          held.release();
        });
        await there();
        await settle();
        assert.equal(sent.length, 1, sent.join(", "));
      });
    }

    for (const command of ["project.new", "project.close"]) {
      test(`${command} chosen twice: done once, and nothing is said`, async () => {
        const { opening } = await call(env.client.api.GET("/project"));
        const held = await hold();
        const { sends, there } = commands[command]!;
        await projectSwitch(page, sends, async () => {
          await menu(command, opening);
          await held.arrived;
          await menu(command, opening);
          await settle();
          assert.equal(await notRun().count(), 0);
          held.release();
        });
        await there();
        // The second click of a double click can also arrive once the first is done: it names the project that was left.
        await menu(command, opening);
        await settle();
        assert.equal(await notRun().count(), 0);
        assert.equal(sent.length, 1, sent.join(", "));
      });
    }

    test("a menu command for another project than the one shown says it did not run", async () => {
      const lines = (await logged()).length;
      sent = [];
      await menu("project.close", "an-opening-not-shown");
      await says("Close did not run: the open project had just changed.");
      assert.deepEqual(sent, []);
      const written = (await logged()).slice(lines).filter((line) => line.includes("project.command-not-run"));
      assert.equal(written.length, 1, written.join("\n"));
      assert.match(written[0]!, /\(project\.close, project-changed\)/);
      await page.getByTestId("dismiss-command-not-run").click();
      assert.equal(await notRun().count(), 0);
    });

    test("Recent: the same project twice is quiet, another one says it did not run", async () => {
      await projectSwitch(page, "close", () => menu("project.close"));
      await noProject();
      const recent = (folder: string) => page.locator(".recent button").and(page.getByTitle(folder, { exact: true }));
      const held = await hold();
      await projectSwitch(page, "open", async () => {
        await recent(second).click();
        await held.arrived;
        await recent(second).click();
        await settle();
        assert.equal(await notRun().count(), 0);
        await recent(first).click();
        await says("Open did not run: Open was still in progress.");
        held.release();
      });
      await shows(second);
      assert.deepEqual(sent, ["open"]);
    });

    test("Reopen Untitled while New is under way, and commands while Save as copies, say they did not run", async () => {
      await startUntitled();
      await importOne("more");
      await projectSwitch(page, "open", () => menu("project.open"));
      const reopen = page.getByTestId("reopen-shelved-untitled");
      await reopen.waitFor();
      const creating = await hold();
      try {
        await menu("project.new");
        await creating.arrived;
        await reopen.click();
        await says("Open did not run: New was still in progress.");
        creating.release();
        await named(/^Untitled$/);
        assert.deepEqual(sent, ["untitled"]);
      } finally {
        await unrouteAndWait(page, creating.release);
      }
      // The event of the core can show the new project before New has its answer; until then Save as is refused.
      await page.locator("[data-testid=save-as]:enabled").waitFor();

      const target = path.join(env.work, `saved-${Date.now()}`);
      await page.evaluate((t) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubSaveDialog(t), target);
      const copying = await hold();
      await menu("project.saveAs");
      await copying.arrived;
      for (const [command, { label }] of Object.entries(commands)) {
        await menu(command);
        await says(`${label} did not run: the project was still being saved.`);
      }
      copying.release();
      await shows(target);
      assert.deepEqual(sent, ["save-as"]);
    });

    test("an answer to the Close question given while Open is under way says Close did not run", async () => {
      await startUntitled();
      await importOne("asked");
      await menu("project.close");
      const discard = page.getByRole("button", { name: "Don't save", exact: true });
      await discard.waitFor();
      const held = await hold();
      await projectSwitch(page, "open", async () => {
        await menu("project.open"); // the native menu still works while the question is shown
        await held.arrived;
        await discard.click();
        await says("Close did not run: Open was still in progress.");
        held.release();
      });
      await shows(second);
      assert.deepEqual(sent, ["open"]);
    });

    test("Save and Save as by shortcut while Save as copies: the answer stays the same, and each is logged", async () => {
      await menu("project.new");
      await named(/^Untitled$/);
      // The event of the core can show the new project before New has its answer; until then Save as is refused.
      await page.locator("[data-testid=save-as]:enabled").waitFor();
      const target = path.join(env.work, `copied-${Date.now()}`);
      await page.evaluate((t) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubSaveDialog(t), target);
      const copying = await hold();
      await menu("project.saveAs");
      await copying.arrived;
      const lines = (await logged()).length;
      await page.keyboard.press("Control+s");
      await saveSays("The project is still being saved.");
      await page.keyboard.press("Control+Shift+s");
      await settle();
      assert.deepEqual(await loggedNotRun(lines), ["project.save, repeated", "project.saveAs, repeated"]);
      assert.equal(await notRun().count(), 0, "said once");
      copying.release();
      await shows(target);
      assert.deepEqual(sent, ["save-as"]);
    });

    test("Save and Save as by shortcut while the Close question is shown: the answer stays the same, and each is logged", async () => {
      await startUntitled();
      await importOne("question");
      await menu("project.close");
      const cancel = page.getByTestId("close-untitled").getByRole("button", { name: "Cancel", exact: true });
      await cancel.waitFor();
      const lines = (await logged()).length;
      await page.keyboard.press("Control+s");
      await saveSays("Another project command is still in progress.");
      await page.keyboard.press("Control+Shift+s");
      await settle();
      assert.deepEqual(await loggedNotRun(lines), ["project.save, busy", "project.saveAs, busy"]);
      assert.equal(await notRun().count(), 0, "said once");
      await cancel.click();
    });

    test("an answer to the Close question about a project no longer shown is logged", async () => {
      await startUntitled();
      await importOne("left");
      await menu("project.close");
      const discard = page.getByRole("button", { name: "Don't save", exact: true });
      await discard.waitFor();
      await call(env.client.api.POST("/project/open", { body: { folder: second } }));
      await shows(second);
      const lines = (await logged()).length;
      sent = [];
      await discard.click();
      await stale().waitFor({ timeout: 5_000 });
      assert.deepEqual(await loggedNotRun(lines), ["project.close, project-changed"]);
      assert.equal(await notRun().count(), 0, "said once");
      assert.deepEqual(sent, []);
    });

    // Each of these first saves the length being typed; another client opens a project before that is answered.
    for (const command of ["project.new", "project.open", "project.close", "project.saveAs"]) {
      test(`${command} waiting for typed text when another project is opened is logged`, async () => {
        if (command === "project.saveAs") {
          await startUntitled();
          await importOne("typed");
          const target = path.join(env.work, `never-${Date.now()}`);
          await page.evaluate((t) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubSaveDialog(t), target);
        }
        await menu("workspace.timeline");
        await page.locator(".timeline-clip button").first().click();
        let release!: () => void;
        const gate = new Promise<void>((resolve) => (release = resolve));
        const lengths = "**/timeline/items/*";
        const saving = page.waitForRequest(lengths, { timeout: 10_000 });
        await page.route(lengths, async (route) => {
          await gate;
          await route.continue();
        });
        try {
          await page.getByLabel("Duration in frames").fill("33");
          const lines = (await logged()).length;
          sent = [];
          await menu(command);
          await saving;
          await call(env.client.api.POST("/project/open", { body: { folder: second } }));
          await stale().waitFor({ timeout: 5_000 });
          assert.deepEqual(await loggedNotRun(lines), [`${command}, project-changed`]);
          assert.equal(await notRun().count(), 0, "said once");
          assert.deepEqual(sent, []);
          await shows(second);
        } finally {
          await unrouteAndWait(page, release);
          await menu("workspace.arrange");
        }
      });
    }
  });
}
