// The assistant message box when the core dies across Chromium and WebKit with the mock shell and a real core that is
// killed: the unsent text, its attachments and the reason of a failed send are there again once the same project is open,
// never in another project, and a message whose send was open comes back without being sent again. Quitting names text
// kept for a project that is not open, also while no core runs or none answers, and the box stays closed until a new core has said which
// project is open. A core that gets the port of the dead one is a new core all the same.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { type AddressInfo, type Socket, connect, createServer } from "node:net";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { followingClient } from "../../../test/current-opening.ts";
import { BROWSERS, type Env, assistantDockSaved, browserNames, fetchRoute, openUi, projectSwitch, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait } from "./harness.ts";

type Driver = {
  emit(event: "core.status", status: { state: string; endpoint: CoreEndpoint | null; message: null }): void;
  stubOpenDialog(paths: string[]): void;
  clickMenu(command: string): void;
  closeWindow(): Promise<{ proceed: boolean; project?: unknown }>;
};
type WithDriver = { __komaDirectorMockDriver: Driver };

const coreDir = path.resolve(import.meta.dirname, "../../../../core");
const AGAIN_AFTER_MS = 1_000;
/** The page waits at most 3 s for settings and 5 s for typed text before it answers a close. */
const CLOSE_ANSWER_MS = 10_000;
const DRAFT_LABEL = "the assistant message (Send)";
const keptLabel = (folder: string) => `the assistant message kept for the project "${path.basename(folder)}"`;
const stopText = (...labels: string[]) => `Not applied yet, so not saved: ${labels.join(", ")}. Do it again to leave without saving it.`;
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

/** One address for several cores, as when the system gives a new core the port of the dead one. */
async function sharedAddress(): Promise<{ to: (endpoint: CoreEndpoint) => CoreEndpoint; drop: () => void; close: () => Promise<void> }> {
  let port = 0;
  const open = new Set<Socket>();
  const server = createServer((page) => {
    const core = connect(port, "127.0.0.1");
    for (const [socket, other] of [[page, core], [core, page]] as const) {
      open.add(socket);
      socket.on("error", () => undefined); // a killed core resets its connections
      socket.on("close", () => {
        open.delete(socket);
        other.destroy();
      });
      socket.pipe(other);
    }
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  const drop = () => open.forEach((socket) => socket.destroy());
  return {
    to(endpoint) {
      port = Number(new URL(endpoint.baseUrl).port);
      return { ...endpoint, baseUrl };
    },
    drop,
    close: () => new Promise((resolve) => {
      server.close(() => resolve());
      drop();
    }),
  };
}

for (const name of browserNames) {
  describe(`assistant draft and a core that dies (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let prompts = 0;
    let shared: Awaited<ReturnType<typeof sharedAddress>> | undefined;

    afterEach(saveOnFailure(() => page, `assistant-draft-restart (${name})`));
    afterEach(async () => {
      await unrouteAndWait(page);
    });

    before(async () => {
      // As in the desktop app, a core started again opens the project that was open.
      env = await startEnv({ untitled: true, maxRestarts: 20 });
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env, { update: { state: "downloaded", version: "99.0.0", message: null } });
      page.on("request", (request) => {
        if (request.method() === "POST" && request.url().endsWith("/assistant/prompt")) prompts += 1;
      });
      await page.getByTestId("assistant-indicator").click();
      await input().waitFor({ timeout: 15_000 });
      await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
      await assistantDockSaved(env.client, "prompt.acp-custom"); // the first test kills the core
    });

    after(async () => {
      await browser?.close();
      await shared?.close();
      await env?.close();
    });

    const input = () => page.getByTestId("assistant-input");
    const chips = () => page.getByTestId("assistant-chip");
    const tell = (state: string, endpoint: CoreEndpoint | null) =>
      page.evaluate(([s, e]) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.emit("core.status", { state: s, endpoint: e, message: null }), [state, endpoint] as const);
    const shows = (folder: string) => page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor({ timeout: 15_000 });
    const folderNow = async () => (await call(env.client.api.GET("/project"))).folder;

    /**
     * Kills the core, tells the page as the shell does, and does `meanwhile` before the page hears of the next core,
     * at the address `at` gives it.
     */
    const killCore = async (meanwhile: () => Promise<unknown> = () => Promise.resolve(), at = (endpoint: CoreEndpoint) => endpoint): Promise<void> => {
      const pid = env.core.pid;
      assert.ok(pid);
      const next = new Promise<CoreEndpoint>((resolve, reject) => {
        const timer = setTimeout(() => { off(); reject(new Error("no new core within 30 s")); }, 30_000);
        const off = env.core.onStatus((status) => {
          if (status.state !== "ready" || !status.endpoint) return;
          clearTimeout(timer);
          off();
          resolve(status.endpoint);
        });
      });
      next.catch(() => undefined);
      process.kill(pid, "SIGKILL");
      await tell("starting", null);
      await page.getByTestId("core-gate").waitFor({ timeout: 10_000 });
      const endpoint = await next;
      env.client = followingClient(endpoint);
      await meanwhile();
      await tell("ready", at(endpoint));
      await input().waitFor({ timeout: 30_000 });
    };

    const attachCut = async () => {
      await input().focus();
      await input().type("@img001");
      await page.getByTestId("mention-option").first().click();
      await chips().first().waitFor({ timeout: 5_000 });
    };
    const newThread = async () => {
      await page.getByTestId("assistant-new-thread").click();
      await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
    };

    test("text and attachments are still in the box when the same project is open again, and never in another one", async () => {
      const own = await folderNow();
      await shows(own);
      await input().fill("unsent text ");
      await attachCut();
      await killCore();
      await shows(own);
      assert.equal(await folderNow(), own);
      assert.equal(await input().inputValue(), "unsent text ");
      assert.equal(await chips().count(), 1);

      // The next core has another project open: its box is empty. The text is there again with its own project.
      await killCore(() => projectWithCuts(env, 2));
      const other = await folderNow();
      assert.notEqual(other, own);
      await shows(other);
      assert.equal(await input().inputValue(), "");
      assert.equal(await chips().count(), 0);
      // Open asks about a job under way, and Fill has just started one for the gap it shows.
      await page.evaluate(() => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu("workspace.fill"));
      await settleShownGap(env, page);
      await page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog([f]), own);
      await projectSwitch(page, "open", () => page.evaluate(() => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu("project.open")));
      await shows(own);
      assert.equal(await input().inputValue(), "unsent text ");
      assert.equal(await chips().count(), 1);
      assert.equal(prompts, 0);
      await input().fill("");
      await page.getByRole("button", { name: /^Remove img001/ }).click();
    });

    const menu = (command: string) =>
      page.evaluate((c) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c), command);
    /** Closes the window as the user does and returns the page's answer. */
    const closeAnswer = () => page.evaluate((ms) => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      const late = new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`the page did not answer the close within ${ms} ms`)), ms);
      });
      const answer = (globalThis as unknown as WithDriver).__komaDirectorMockDriver.closeWindow();
      return Promise.race([answer, late]).finally(() => clearTimeout(timer));
    }, CLOSE_ANSWER_MS);
    /** The same, only whether the window may close. */
    const closeWindow = async () => (await closeAnswer()).proceed;
    const openFolder = async (folder: string) => {
      await page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog([f]), folder);
      await projectSwitch(page, "open", () => menu("project.open"));
      await shows(folder);
    };
    /** The value of the box at the first moment it can be typed into. */
    const firstOpen = async () => {
      const handle = await page.waitForFunction(() => {
        const box = document.querySelector<HTMLTextAreaElement>("[data-testid=assistant-input]");
        return box && !box.disabled ? { value: box.value } : null;
      }, undefined, { timeout: 20_000 });
      return (await handle.jsonValue())!.value;
    };

    test("quitting names text kept for a project that is not open; switching does not, and back in its box it counts once", async () => {
      const own = await folderNow();
      await shows(own);
      await input().fill("kept text");
      await killCore(async () => {
        await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, "quit-other") } }));
      });
      await shows(path.join(env.work, "quit-other"));
      const notice = page.getByTestId("save-notice");
      assert.equal(await closeWindow(), false);
      assert.equal(await notice.locator("span").textContent(), stopText(keptLabel(own)));

      // The restart for an update is refused and says why, without asking for changes of the open project.
      await page.getByRole("button", { name: "Update ready" }).click();
      const settings = page.getByTestId("settings-dialog");
      await settings.getByRole("button", { name: "Restart and install" }).click();
      await settings.getByRole("alert").filter({ hasText: `Not applied yet, so not saved: ${keptLabel(own)}.` }).waitFor({ timeout: 10_000 });
      assert.equal(await settings.getByText("Save or discard project changes").count(), 0);
      await settings.getByRole("button", { name: "Done" }).click();
      await settings.waitFor({ state: "hidden", timeout: 10_000 });

      // No project open: Close itself does not stop, quitting does.
      await projectSwitch(page, "close", () => menu("project.close"));
      await page.getByTestId("project-name").filter({ hasText: "No project" }).waitFor({ timeout: 15_000 });
      assert.equal(await closeWindow(), false);
      assert.equal(await notice.locator("span").textContent(), stopText(keptLabel(own)));
      await page.waitForTimeout(AGAIN_AFTER_MS + 100);
      assert.equal(await closeWindow(), true, "asked again, it goes");

      await openFolder(own);
      assert.equal(await input().inputValue(), "kept text");
      assert.equal(await closeWindow(), false);
      assert.equal(await notice.locator("span").textContent(), stopText(DRAFT_LABEL), "named once");
      await input().fill("");
    });

    test("the box stays closed until a new core has said which project is open, and earlier text survives two dead cores", async () => {
      const own = await folderNow();
      await shows(own);
      await input().fill("before both");
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      let failing = false;
      await page.route(/\/project$/, async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        if (failing) return route.fulfill({
          status: 500,
          headers: { "Access-Control-Allow-Origin": env.origin },
          json: { error: { type: "TestError", message: "no answer for the test" } },
        });
        await gate;
        await route.continue().catch(() => undefined); // its core may be gone
      });
      const closed = async () => {
        assert.equal(await input().isDisabled(), true);
        assert.equal(await input().getAttribute("placeholder"), "Opening the project…");
        assert.equal(await page.getByTestId("assistant-attach").isDisabled(), true);
        assert.equal(await input().inputValue(), "");
      };
      try {
        await killCore();
        await closed();
        await killCore();
        await closed();
        release();
        assert.equal(await firstOpen(), "before both", "the box opens with its text");

        // A read that fails later neither closes the box nor takes the focus.
        await input().focus();
        failing = true;
        const failed = page.waitForResponse((r) => /\/project$/.test(r.url()) && r.status() === 500, { timeout: 10_000 });
        const { project } = await call(env.client.api.GET("/project"));
        await call(env.client.api.PUT("/cuts/order", { body: { order: project.cuts.map((cut) => cut.id).reverse() } }));
        await failed;
        await page.getByText("no answer for the test").first().waitFor({ timeout: 10_000 });
        assert.equal(await input().isDisabled(), false);
        assert.equal(await input().evaluate((box) => box === document.activeElement), true);
        assert.equal(await input().inputValue(), "before both");

        // The first read of the next core fails: the box opens with the first one that succeeds, without a restart.
        await killCore();
        await page.getByText("no answer for the test").first().waitFor({ timeout: 10_000 });
        await closed();
        failing = false;
        await call(env.client.api.PUT("/cuts/order", { body: { order: project.cuts.map((cut) => cut.id) } }));
        assert.equal(await firstOpen(), "before both");
      } finally {
        await unrouteAndWait(page, release);
      }
      await input().fill("");
    });

    test("a message whose send was open comes back with a note and is not sent again", async () => {
      const own = await folderNow();
      await shows(own);
      await newThread();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      // The core takes the message; the page never gets the answer before the core dies.
      const taken = page.waitForRequest("**/assistant/prompt", { timeout: 10_000 });
      await page.route("**/assistant/prompt", async (route) => {
        await fetchRoute(route).catch(() => undefined); // the core is killed while fetching
        await gate;
        await route.abort("connectionreset").catch(() => undefined); // the core or request is already gone after killCore
      });
      const before = prompts;
      try {
        await input().fill("hello");
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
        await input().press("Enter");
        await taken;
        await page.locator("[data-testid=assistant-entry][data-kind=user]").first().waitFor({ timeout: 30_000 });
        await input().fill("newer");
        await killCore();
        await shows(own);
        await page.getByTestId("assistant-send-error").filter({ hasText: "It may have reached the agent" }).waitFor({ timeout: 10_000 });
        assert.equal(await input().inputValue(), "hello\nnewer");
        // A ready agent is what a message sent by itself would go to.
        await newThread();
        assert.equal(await page.locator("[data-testid=assistant-entry][data-kind=user]").count(), 0);
        assert.equal(await input().inputValue(), "hello\nnewer");
        assert.equal(prompts, before + 1, "never sent again by itself");
      } finally {
        await unrouteAndWait(page, release);
      }
      assert.equal(await input().inputValue(), "hello\nnewer", "the late end of the old request changes nothing");
      await input().fill("");
    });

    test("a new core at the address of the dead one is shown nothing of it, and the text stays with its project", async () => {
      const own = await folderNow();
      const address = (shared = await sharedAddress()); // left open: the next test starts on this core
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      try {
        await killCore(undefined, address.to);
        await shows(own);
        await input().fill("same address");

        // The same core: only the connection is lost and made again, and the page stays as it is.
        await input().evaluate((box) => (box.dataset.before = "yes"));
        const again = page.waitForEvent("websocket", { timeout: 10_000 }).then((socket) => socket.waitForEvent("framereceived", { timeout: 10_000 }));
        address.drop();
        await again;
        assert.equal(await input().getAttribute("data-before"), "yes", "the workbench was not built again");
        assert.equal(await input().inputValue(), "same address");
        await shows(own);

        const other = path.join(env.work, "same-address-other");
        await page.route(/\/project$/, async (route) => {
          if (route.request().method() === "GET") await gate;
          await route.continue().catch(() => undefined); // its core may be gone
        });
        await killCore(() => call(env.client.api.POST("/project/create", { body: { folder: other } })), address.to);
        assert.equal(await input().isDisabled(), true, "the new core has not said which project is open");
        assert.equal(await input().inputValue(), "");
        assert.notEqual(await page.getByTestId("project-name").textContent(), path.basename(own));
        await unrouteAndWait(page, release);
        await shows(other);
        assert.equal(await firstOpen(), "");
        await openFolder(own);
        assert.equal(await input().inputValue(), "same address");
        await input().fill("");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    const holdsClose = () => page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", { cancelable: true })));

    test("quitting while no core runs names every kept text once; asked again it goes, and Restart core brings the text back", async () => {
      const first = await folderNow();
      await shows(first);
      await killCore(async () => {
        await tell("failed", null);
        await page.getByTestId("core-state").filter({ hasText: "failed" }).waitFor({ timeout: 10_000 });
        assert.equal(await holdsClose(), false, "nothing is kept: closing asks nothing, as before");
      });
      await shows(first);
      await input().fill("for the first");
      const second = path.join(env.work, "no-core-second");
      await killCore(async () => {
        await call(env.client.api.POST("/project/create", { body: { folder: second } }));
      });
      await shows(second);
      await input().fill("for the second");
      await killCore(async () => {
        await tell("failed", null);
        await page.getByTestId("core-state").filter({ hasText: "failed" }).waitFor({ timeout: 10_000 });
        assert.equal(await holdsClose(), true);
        assert.equal(await closeWindow(), false);
        const notice = page.getByTestId("save-notice").locator("span");
        assert.equal(await notice.textContent(), stopText(keptLabel(first), keptLabel(second)));
        await page.waitForTimeout(AGAIN_AFTER_MS + 100);
        const answer = await closeAnswer();
        assert.equal(answer.proceed, true, "asked again, it goes");
        assert.equal("project" in answer, false, "it does not say that no project is open: a new core would refuse the quit");
      });
      await shows(second);
      assert.equal(await firstOpen(), "for the second");
      await input().fill("");
      await openFolder(first);
      assert.equal(await input().inputValue(), "for the first");
      await input().fill("");
    });

    test("quitting while a ready core fails its health check names the kept text", async () => {
      const own = await folderNow();
      await shows(own);
      await input().fill("kept while the check fails");
      await killCore(async () => {
        await page.route("**/health", (route) => route.abort("failed"));
        try {
          await tell("ready", env.core.status.endpoint);
          await page.getByTestId("core-reconnect").waitFor({ timeout: 15_000 });
          assert.equal(await page.getByTestId("core-state").textContent(), "ready");
          assert.equal(await holdsClose(), true);
          assert.equal(await closeWindow(), false);
          assert.equal(await page.getByTestId("save-notice").locator("span").textContent(), stopText(keptLabel(own)));
        } finally {
          await unrouteAndWait(page);
        }
        await tell("starting", null); // so that the next `ready` checks the health again
        await page.getByTestId("core-state").filter({ hasText: "starting" }).waitFor({ timeout: 10_000 });
      });
      await shows(own);
      assert.equal(await firstOpen(), "kept while the check fails");
      await input().fill("");
    });
  });
}
