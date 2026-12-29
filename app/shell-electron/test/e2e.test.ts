// Electron end-to-end tests: launch, security & CORS boundaries, core crash and recovery,
// a core that cannot start, renderer crash and reload, and quitting without leaving the core behind.
import assert from "node:assert/strict";
import { after, describe, test } from "node:test";
import type { Page } from "playwright-core";
import { corePid, type Launched, launch } from "./launch.ts";

const text = (page: Page, id: string): Promise<string> => page.locator(`[data-testid=${id}]`).innerText();

async function waitText(page: Page, id: string, expected: string | RegExp, timeout = 30_000): Promise<void> {
  await page.locator(`[data-testid=${id}]`).filter({ hasText: expected }).waitFor({ timeout });
}

/** The UI is fully connected: core ready, /health answered over CORS, event WebSocket open. */
async function connected(page: Page): Promise<void> {
  await waitText(page, "core-state", /^ready$/);
  await waitText(page, "core-health", /^api \d+$/);
  await waitText(page, "core-events", /^open$/);
}

function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function until(check: () => boolean | Promise<boolean>, what: string, ms = 15_000): Promise<void> {
  const deadline = Date.now() + ms;
  while (!(await check())) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 100));
  }
}

interface CoreEndpoint {
  baseUrl: string;
  token: string;
}

const getEndpoint = (page: Page): Promise<CoreEndpoint | undefined> =>
  page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ ok: boolean; value: { endpoint?: CoreEndpoint } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });

const token = async (page: Page): Promise<string | undefined> => (await getEndpoint(page))?.token;

describe("electron shell", () => {
  let shell: Launched;
  after(async () => {
    await shell?.close();
  });

  test("launch: the UI loads from its own origin and reaches the core over HTTP and WebSocket", async () => {
    shell = await launch();
    const { app, page } = shell;
    assert.equal(await page.evaluate(() => location.origin), "komadirector://ui");
    await connected(page);
    assert.match(await text(page, "app-info"), /electron shell/);
    // Security defaults (Shell boundary rule 4): nothing of Node or Electron in the page, only the contract bridge.
    const surface = await page.evaluate(() => {
      const g = globalThis as Record<string, unknown>;
      const bridge = g.komaDirectorShell as Record<string, unknown> | undefined;
      return {
        require: typeof g.require,
        process: typeof g.process,
        Buffer: typeof g.Buffer,
        hasElectron: "electron" in window,
        hasIpcRenderer: "ipcRenderer" in window,
        bridgeKeys: bridge ? Object.keys(bridge).sort() : [],
        popupBlocked: window.open("https://example.com") === null,
      };
    });
    assert.deepEqual(surface, {
      require: "undefined",
      process: "undefined",
      Buffer: "undefined",
      hasElectron: false,
      hasIpcRenderer: false,
      bridgeKeys: ["invoke", "kind", "listen"],
      popupBlocked: true,
    });
    const prefs = await app.evaluate(({ BrowserWindow }) => {
      const wc = BrowserWindow.getAllWindows()[0]!.webContents as unknown as {
        getLastWebPreferences(): { contextIsolation?: boolean; nodeIntegration?: boolean; sandbox?: boolean } | undefined;
      };
      const p = wc.getLastWebPreferences();
      return { contextIsolation: p?.contextIsolation, nodeIntegration: p?.nodeIntegration, sandbox: p?.sandbox };
    });
    assert.deepEqual(prefs, { contextIsolation: true, nodeIntegration: false, sandbox: true });
    // The window did not take focus.
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null), false);

    // Custom UI protocol blocks path traversal, malformed encodings and foreign hosts.
    const sameOriginBlocked = await page.evaluate(async () => {
      const paths = [
        "komadirector://ui/%2e%2e/package.json",
        "komadirector://ui/../package.json",
        "komadirector://ui/%E0%A4%A",
      ];
      return Promise.all(paths.map((url) => fetch(url).then((r) => r.status)));
    });
    assert.deepEqual(sameOriginBlocked, [404, 404, 404]);

    const foreignHostBlocked = await page.evaluate(async () => {
      try {
        const res = await fetch("komadirector://other/index.html");
        return res.status === 404;
      } catch {
        // Cross-origin custom-scheme fetch without CORS headers rejects in Chromium.
        return true;
      }
    });
    assert.equal(foreignHostBlocked, true);

    // Core enforces CORS origin allowlist and bearer token auth.
    const ep = await getEndpoint(page);
    assert.ok(ep);
    const allowed = await fetch(`${ep.baseUrl}/health`, {
      headers: { Authorization: `Bearer ${ep.token}`, Origin: "komadirector://ui" },
    });
    assert.equal(allowed.status, 200);
    assert.equal(allowed.headers.get("access-control-allow-origin"), "komadirector://ui");

    const foreign = await fetch(`${ep.baseUrl}/health`, {
      headers: { Authorization: `Bearer ${ep.token}`, Origin: "http://evil.example" },
    });
    assert.equal(foreign.headers.get("access-control-allow-origin"), null);

    const noToken = await fetch(`${ep.baseUrl}/health`);
    assert.equal(noToken.status, 401);
  });

  test("core crash: the shell restarts the core and the UI reconnects with the new endpoint", async () => {
    const { app, page } = shell;
    const before = await token(page);
    const pid = await corePid(app);
    assert.ok(pid);
    process.kill(pid, "SIGKILL");
    await until(() => !isAlive(pid), "the core to die");
    await until(async () => {
      const t = await token(page);
      return t !== undefined && t !== before;
    }, "a new core");
    await connected(page);
    const next = await corePid(app);
    assert.ok(next && next !== pid && isAlive(next));
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null), false);
  });

  test("navigation away from the UI is prevented by will-navigate", async () => {
    const { app, page } = shell;
    // Observe the main-process will-navigate event so we verify both that navigation was attempted and prevented.
    const blocked = app.evaluate(
      ({ BrowserWindow }) =>
        new Promise<{ url: string; prevented: boolean }>((resolve) => {
          BrowserWindow.getAllWindows()[0]!.webContents.once("will-navigate", (event, url) => {
            resolve({ url, prevented: event.defaultPrevented });
          });
        }),
    );
    await page.evaluate(() => {
      const link = document.createElement("a");
      link.href = "https://example.com/";
      document.body.append(link);
      link.click();
      link.remove();
    });
    assert.deepEqual(await blocked, { url: "https://example.com/", prevented: true });
    assert.equal(await page.evaluate(() => location.origin), "komadirector://ui");
  });

  test("renderer crash: the window reloads and reconnects to the same core", async () => {
    const { app, page } = shell;
    const before = await token(page);
    await page.evaluate(() => ((window as unknown as { __marker: number }).__marker = 1));
    await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]!.webContents.forcefullyCrashRenderer());
    // Playwright's page handle stays "crashed" after the reload; read the new page from the main process.
    const inPage = <T>(js: string): Promise<T | null> =>
      app.evaluate(
        ({ BrowserWindow }, js) => BrowserWindow.getAllWindows()[0]!.webContents.executeJavaScript(js).catch(() => null),
        js,
      ) as Promise<T | null>;
    const ui = (id: string) => `document.querySelector('[data-testid=${id}]')?.textContent ?? null`;
    await until(
      async () =>
        (await inPage<boolean>('!("__marker" in window) && "komaDirectorShell" in window')) === true &&
        (await inPage<string>(ui("core-state"))) === "ready" &&
        /^api \d+$/.test((await inPage<string>(ui("core-health"))) ?? "") &&
        (await inPage<string>(ui("core-events"))) === "open",
      "the reloaded window to reconnect",
      30_000,
    );
    const after = await inPage<string>(
      'window.komaDirectorShell.invoke("core.status", null).then((r) => r.value.endpoint && r.value.endpoint.token)',
    );
    assert.equal(after, before, "the core must not restart for a renderer crash");
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null), false);
  });

  test("quit: no core process outlives the app", async () => {
    const pid = await corePid(shell.app);
    assert.ok(pid && isAlive(pid));
    await shell.close();
    await until(() => !isAlive(pid), "the core to exit");
  });
});

describe("electron shell without a usable core", () => {
  test("a core that cannot start is reported as failed and not retried in a loop", async () => {
    const shell = await launch({ KOMADIRECTOR_CORE_PYTHON: "/no/such/python" });
    try {
      const { page } = shell;
      await waitText(page, "core-state", /^failed$/);
      assert.match(await text(page, "core-message"), /could not start the core/);
      await new Promise((r) => setTimeout(r, 1500));
      assert.equal(await text(page, "core-state"), "failed");
      assert.equal(await text(page, "core-health"), "…");
    } finally {
      await shell.close();
    }
  });
});

// Runs only with a built bundle: KOMADIRECTOR_TEST_BUNDLE=<build>/komadirector-core (core/packaging/build-bundle.ps1).
// Only this test hands it to the shell (as KOMADIRECTOR_CORE_BUNDLE); the others keep the development core.
describe("electron shell with the bundled core", { skip: !process.env.KOMADIRECTOR_TEST_BUNDLE }, () => {
  test("the shell starts the bundle instead of the development core and the UI connects", async () => {
    const bundled = await launch({ KOMADIRECTOR_CORE_BUNDLE: process.env.KOMADIRECTOR_TEST_BUNDLE! });
    try {
      await connected(bundled.page);
      const endpoint = await getEndpoint(bundled.page);
      assert.ok(endpoint);
      const response = await fetch(`${endpoint.baseUrl}/plugins`, { headers: { Authorization: `Bearer ${endpoint.token}` } });
      const ids = ((await response.json()) as { plugins: { id: string }[] }).plugins.map((p) => p.id);
      // The bundle carries the plugins without extra dependencies, never the development fakes.
      assert.ok(ids.includes("generate.gemini"), ids.join(", "));
      assert.ok(!ids.includes("generate.fake-blend"), ids.join(", "));
    } finally {
      await bundled.close();
    }
  });
});
