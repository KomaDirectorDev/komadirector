// Local auto-update test (Windows): proves on this PC, without any public release repository,
// that an installed old version finds a newer version on a feed, downloads it, shuts its core down
// when idle, installs it and restarts as the new version.
//
//   npm run test:update-local -w @komadirector/shell-electron            # two hops: N -> N+1 -> N+2
//   npm run test:update-local -w @komadirector/shell-electron -- --hops=1
//
// How (docs/release.md, "Local update test"):
// 1. Builds N, N+1, ... with `package.mts --update-test-feed=http://127.0.0.1:<port> --version=<v>`:
//    a separate, unsigned test product ("KomaDirector Update Test", its own app ID, no shortcuts) whose
//    app-update.yml names a generic feed on the loopback interface. Such a build updates only in test
//    mode and a release build never in test mode (src/update-feed.ts), so no environment variable can
//    redirect a release feed. The repository's package.json version is never changed.
// 2. Serves the next version's feed (latest.yml, installer, blockmap) from 127.0.0.1 only.
// 3. Installs N silently into a temporary folder and starts it off screen without focus
//    (KOMADIRECTOR_TEST=1) with a temporary Chromium profile and core settings folder.
// 4. Drives `update.check`, `update.download` and `update.apply` through the app's own shell contract
//    (over the Chrome DevTools protocol), then waits for the installer to restart the app and checks
//    that the new process runs the new version from the same folder, in test mode, with a core that
//    accepted the update handshake (`--update-shutdown`). The second hop downloads differentially (the
//    first update leaves the old installer in the updater cache).
// 5. Starts the final version once more through the contract (version, core ready, no update), then
//    uninstalls and removes every temporary folder, profile, cache and registry entry.
//
// Not covered (needs a signed release): the Windows publisher check of the downloaded
// installer (an unsigned build has no `publisherName`, so electron-updater skips it), the installer's
// visible window (test mode installs silently), and macOS.
//
// Never touches a real KomaDirector install, the user's app profile or core settings: it refuses to
// start when test-product leftovers exist and compares the real folders before and after.
import { type ChildProcess, execFileSync, spawn } from "node:child_process";
import { createReadStream, cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from "node:fs";
import { type IncomingMessage, type ServerResponse, createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { type Page, chromium } from "playwright-core";
import { UPDATE_TEST_APP } from "../installer/config.ts";
import { terminate } from "../src/core.ts";
import { DESKTOP_PROFILE } from "../src/profile-names.ts";

if (process.platform !== "win32") throw new Error("the local update test runs on Windows (macOS requires a signed build)");
const npmCli = process.env.npm_execpath;
if (!npmCli) throw new Error("run this through npm: npm run test:update-local -w @komadirector/shell-electron");

const shellDir = path.resolve(import.meta.dirname, "..");
const appRoot = path.resolve(shellDir, "..");
const repoRoot = path.resolve(appRoot, "..");
const outDir = path.join(repoRoot, "build", "installer", "out");
const hops = Number(process.argv.find((a) => a.startsWith("--hops="))?.slice(7) ?? "2");
if (!Number.isInteger(hops) || hops < 1 || hops > 3) throw new Error("--hops must be 1, 2 or 3");

const product = UPDATE_TEST_APP.productName;
const exeName = `${product}.exe`;
const base = (JSON.parse(readFileSync(path.join(shellDir, "package.json"), "utf8")) as { version: string }).version;
const [major, minor, patch] = base.split(".").map(Number) as [number, number, number];
const versions = Array.from({ length: hops + 1 }, (_, i) => `${major}.${minor}.${patch + i}`);

const appData = process.env.APPDATA ?? "";
const localAppData = process.env.LOCALAPPDATA ?? "";
if (!appData || !localAppData) throw new Error("APPDATA and LOCALAPPDATA must be set");
/** Where a real KomaDirector keeps its install, profile, core settings and update cache: never touched. */
const realPlaces = [
  path.join(appData, "komadirector"),
  path.join(appData, "@komadirector"),
  path.join(appData, DESKTOP_PROFILE),
  path.join(localAppData, "komadirector-updater"),
  path.join(localAppData, "Programs", "KomaDirector"),
];
/** Where the test product's own leftovers would be (removed at the end). */
const testUserData = path.join(appData, product);
let testUpdaterCache = path.join(localAppData, `${UPDATE_TEST_APP.name}-updater`);

const log = (message: string): void => console.log(`[update-local-test] ${message}`);

function powershell(command: string): string {
  return execFileSync("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", command], { encoding: "utf8", windowsHide: true }).trim();
}

/** Names, sizes and times two levels deep: enough to see a write to the real profile or settings. */
function fingerprint(): string {
  const entries: string[] = [];
  const walk = (dir: string, depth: number): void => {
    if (!existsSync(dir)) return;
    for (const name of readdirSync(dir)) {
      const file = path.join(dir, name);
      try {
        const s = statSync(file);
        entries.push(`${file}|${s.size}|${s.mtimeMs}`);
        if (s.isDirectory() && depth > 0) walk(file, depth - 1);
      } catch {
        entries.push(`${file}|unreadable`);
      }
    }
  };
  for (const place of realPlaces) {
    entries.push(`${place}|${existsSync(place)}`);
    walk(place, 1);
  }
  return entries.sort().join("\n");
}

function testUninstallEntries(): string {
  return powershell(
    `Get-ChildItem 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall' | Get-ItemProperty | ` +
      `Where-Object { $_.DisplayName -like '${product}*' } | ForEach-Object { $_.PSChildName }`,
  );
}

interface ProcessInfo { ProcessId: number; ParentProcessId: number; ExecutablePath: string | null; CommandLine: string | null }

function processesUnder(folder: string): ProcessInfo[] {
  const out = powershell(
    `@(Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith('${folder.replace(/'/g, "''")}', 'OrdinalIgnoreCase') } | ` +
      "Select-Object ProcessId, ParentProcessId, ExecutablePath, CommandLine) | ConvertTo-Json -Compress",
  );
  if (!out) return [];
  const parsed = JSON.parse(out) as ProcessInfo | ProcessInfo[];
  return Array.isArray(parsed) ? parsed : [parsed];
}

function killUnder(folder: string): void {
  for (const p of processesUnder(folder)) {
    try {
      execFileSync("taskkill.exe", ["/PID", String(p.ProcessId), "/T", "/F"], { stdio: "ignore", windowsHide: true });
    } catch {
      // already gone
    }
  }
}

/** Runs an NSIS installer or uninstaller with verbatim arguments (/D= must be last and unquoted). */
async function runNsis(exe: string, args: string, timeoutMs: number): Promise<void> {
  // Through cmd.exe: the path has spaces, and NSIS needs /D= unquoted at the end of its command line.
  const child = spawn(`"${exe}" ${args}`, { shell: true, windowsHide: true, stdio: "ignore" });
  const code = await Promise.race([
    new Promise<number | null>((resolve) => child.once("exit", resolve)),
    sleep(timeoutMs).then(() => "timeout" as const),
  ]);
  if (code !== 0) throw new Error(`${path.basename(exe)} ${args}: ${code === "timeout" ? "timed out" : `exit ${code}`}`);
}

// ---------------------------------------------------------------------------------------------
// The feed server: 127.0.0.1 only, serves one folder, supports single and multiple byte ranges
// (the differential download asks for several ranges in one request).

interface FeedLog { path: string; range: string | null; status: number; bytes: number }
const feedLog: FeedLog[] = [];
/** latest.yml comes from the target version's folder; installers and blockmaps of every version
 * from one shared folder (a differential download also fetches the installed version's blockmap). */
let feedVersionDir: string | null = null;
let feedFilesDir: string | null = null;

function serveFeed(req: IncomingMessage, res: ServerResponse): void {
  const name = decodeURIComponent(new URL(req.url ?? "/", "http://127.0.0.1").pathname).replace(/^\/+/, "");
  const dir = name === "latest.yml" ? feedVersionDir : feedFilesDir;
  const file = dir && name && !name.includes("/") && !name.includes("\\") && !name.includes("..") ? path.join(dir, name) : null;
  const record = (status: number, bytes: number): void => {
    feedLog.push({ path: name, range: req.headers.range ?? null, status, bytes });
  };
  if (!file || !existsSync(file) || !statSync(file).isFile()) {
    res.writeHead(404).end();
    record(404, 0);
    return;
  }
  const size = statSync(file).size;
  const type = name.endsWith(".yml") ? "text/yaml" : "application/octet-stream";
  const range = req.headers.range;
  if (!range) {
    res.writeHead(200, { "Content-Type": type, "Content-Length": size, "Accept-Ranges": "bytes" });
    createReadStream(file).pipe(res);
    record(200, size);
    return;
  }
  const parts = range.replace(/^bytes=/, "").split(",").map((part) => {
    const [a, b] = part.trim().split("-");
    const start = a === "" ? size - Number(b) : Number(a);
    const end = a === "" || b === "" ? size - 1 : Math.min(Number(b), size - 1);
    return { start, end };
  });
  if (parts.some((p) => !Number.isFinite(p.start) || p.start > p.end)) {
    res.writeHead(416, { "Content-Range": `bytes */${size}` }).end();
    record(416, 0);
    return;
  }
  if (parts.length === 1) {
    const [{ start, end }] = parts as [{ start: number; end: number }];
    res.writeHead(206, { "Content-Type": type, "Content-Length": end - start + 1, "Content-Range": `bytes ${start}-${end}/${size}` });
    createReadStream(file, { start, end }).pipe(res);
    record(206, end - start + 1);
    return;
  }
  const boundary = `komadirector${Date.now()}`;
  const heads = parts.map((p) => `\r\n--${boundary}\r\nContent-Type: ${type}\r\nContent-Range: bytes ${p.start}-${p.end}/${size}\r\n\r\n`);
  const tail = `\r\n--${boundary}--\r\n`;
  const length = heads.reduce((n, h, i) => n + Buffer.byteLength(h) + parts[i]!.end - parts[i]!.start + 1, 0) + Buffer.byteLength(tail);
  res.writeHead(206, { "Content-Type": `multipart/byteranges; boundary=${boundary}`, "Content-Length": length });
  void (async () => {
    for (const [i, p] of parts.entries()) {
      res.write(heads[i]);
      for await (const chunk of createReadStream(file, { start: p.start, end: p.end })) res.write(chunk);
    }
    res.end(tail);
  })();
  record(206, length);
}

// ---------------------------------------------------------------------------------------------
// The installed app, driven through its shell contract over the Chrome DevTools protocol.

interface Shell { invoke: (command: string, args?: unknown) => Promise<{ ok: boolean; value?: unknown; error?: { message: string } }> }
interface Running { child: ChildProcess; page: Page; close: () => Promise<void> }

async function startInstalled(exe: string, profile: string): Promise<Running> {
  const port = 9300 + Math.floor(Math.random() * 600);
  const child = spawn(exe, [`--remote-debugging-port=${port}`, `--user-data-dir=${path.join(profile, "electron")}`], {
    env: { ...process.env, KOMADIRECTOR_TEST: "1", KOMADIRECTOR_CONFIG_DIR: path.join(profile, "config") },
    stdio: ["ignore", "ignore", "ignore"],
  });
  let browser: Awaited<ReturnType<typeof chromium.connectOverCDP>> | null = null;
  for (let i = 0; !browser && i < 60; i++) {
    browser = await chromium.connectOverCDP(`http://127.0.0.1:${port}`).catch(async () => { await sleep(500); return null; });
  }
  if (!browser) throw new Error("the app did not open its debugging port");
  let page = browser.contexts().flatMap((c) => c.pages())[0];
  for (let i = 0; !page && i < 40; i++) {
    await sleep(250);
    page = browser.contexts().flatMap((c) => c.pages())[0];
  }
  if (!page) throw new Error("no window");
  await page.waitForLoadState("load");
  const connected = browser;
  return { child, page, close: async () => { await connected.close().catch(() => undefined); } };
}

async function invoke<T>(page: Page, command: string, args: unknown = null): Promise<T> {
  const result = await page.evaluate(
    ([c, a]) => (globalThis as unknown as { komaDirectorShell: Shell }).komaDirectorShell.invoke(c as string, a),
    [command, args] as const,
  );
  if (!result.ok) throw new Error(`${command}: ${result.error?.message ?? "failed"}`);
  return result.value as T;
}

interface UpdateStatus { state: string; version: string | null; message: string | null }

async function waitFor<T>(what: string, timeoutMs: number, probe: () => Promise<T | null> | T | null): Promise<T> {
  const until = Date.now() + timeoutMs;
  for (;;) {
    const value = await probe();
    if (value !== null) return value;
    if (Date.now() > until) throw new Error(`timed out waiting for ${what}`);
    await sleep(500);
  }
}

async function coreReady(page: Page): Promise<void> {
  await waitFor("the core", 90_000, async () => {
    const s = await invoke<{ state: string; message: string | null }>(page, "core.status");
    if (s.state === "failed") throw new Error(`core failed: ${s.message}`);
    return s.state === "ready" ? true : null;
  });
}

// ---------------------------------------------------------------------------------------------

const before = fingerprint();
const leftovers = testUninstallEntries();
if (leftovers || existsSync(testUserData)) {
  throw new Error(`leftovers of an earlier "${product}" run (registry: ${leftovers || "none"}, ${testUserData}); uninstall it first`);
}

const root = mkdtempSync(path.join(tmpdir(), "komadirector-update-test-"));
const installDir = path.join(root, "install");
const profile = path.join(root, "profile");
const exe = path.join(installDir, exeName);
const server = createServer(serveFeed);
await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
const feedUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
log(`versions ${versions.join(" -> ")}, feed ${feedUrl}, temp ${root}`);

const results: string[] = [];
let failed = false;
let running: Running | null = null;
try {
  // 1. Build every version into its own feed folder.
  const setups = new Map<string, string>();
  for (const version of versions) {
    log(`building ${version}`);
    execFileSync(process.execPath, [npmCli, "run", "package", "-w", "@komadirector/shell-electron", "--", `--update-test-feed=${feedUrl}`, `--version=${version}`], {
      cwd: appRoot,
      stdio: "inherit",
    });
    const dir = path.join(root, "feeds", version);
    const files = path.join(root, "feed-files");
    mkdirSync(dir, { recursive: true });
    mkdirSync(files, { recursive: true });
    cpSync(path.join(outDir, "latest.yml"), path.join(dir, "latest.yml"));
    let setup: string | undefined;
    for (const name of readdirSync(outDir)) {
      if (name.endsWith("-setup.exe.blockmap")) cpSync(path.join(outDir, name), path.join(files, name));
      if (name.endsWith("-setup.exe")) {
        cpSync(path.join(outDir, name), path.join(files, name));
        setup = path.join(files, name);
      }
    }
    const clientConfig = readFileSync(path.join(outDir, "win-unpacked", "resources", "app-update.yml"), "utf8");
    const cacheName = /^updaterCacheDirName:\s*(\S+)/m.exec(clientConfig)?.[1];
    if (cacheName) testUpdaterCache = path.join(localAppData, cacheName);
    if (/^publisherName:/m.test(clientConfig)) throw new Error("an unsigned test build must not name a publisher");
    if (!setup) throw new Error(`no installer for ${version}`);
    setups.set(version, setup);
  }
  feedFilesDir = path.join(root, "feed-files");
  rmSync(path.join(repoRoot, "build", "installer"), { recursive: true, force: true });
  if (existsSync(testUpdaterCache)) throw new Error(`the test updater cache ${testUpdaterCache} already exists`);

  // 2. Install the oldest version silently into the temporary folder.
  log(`installing ${versions[0]} into ${installDir}`);
  let t = Date.now();
  await runNsis(setups.get(versions[0]!)!, `/S /D=${installDir}`, 600_000);
  results.push(`install ${versions[0]}: ${((Date.now() - t) / 1000).toFixed(0)} s`);
  if (!existsSync(exe)) throw new Error(`no ${exeName} after the install`);

  // 3. Each hop: old version checks, downloads, applies; the installer restarts the new version.
  for (let hop = 1; hop <= hops; hop++) {
    const from = versions[hop - 1]!;
    const to = versions[hop]!;
    feedVersionDir = path.join(root, "feeds", to);
    const logStart = feedLog.length;
    running = await startInstalled(exe, profile);
    const page = running.page;
    const info = await invoke<{ version: string; name: string }>(page, "app.info");
    if (info.version !== from) throw new Error(`expected ${from} to run, got ${info.version}`);
    await coreReady(page);
    const available = await waitFor("update.check", 60_000, async () => {
      let s = await invoke<UpdateStatus>(page, "update.status");
      if (["idle", "none", "failed"].includes(s.state)) s = await invoke<UpdateStatus>(page, "update.check");
      if (s.state === "unsupported") throw new Error("the installed test build does not support updates");
      return s.state === "available" ? s : null;
    });
    if (available.version !== to) throw new Error(`check found ${available.version}, expected ${to}`);
    t = Date.now();
    void invoke(page, "update.download").catch(() => undefined);
    const downloaded = await waitFor("update.download", 600_000, async () => {
      const s = await invoke<UpdateStatus>(page, "update.status");
      if (s.state === "available" && s.message) throw new Error(`download failed: ${s.message}`);
      return s.state === "downloaded" ? s : null;
    });
    const downloadSeconds = (Date.now() - t) / 1000;
    if (downloaded.version !== to) throw new Error(`downloaded ${downloaded.version}, expected ${to}`);

    // Apply: the core must accept the idle shutdown, then the app quits and the installer runs.
    const oldPid = running.child.pid;
    t = Date.now();
    void invoke(page, "update.apply", { hasUnsavedChanges: false }).catch(() => undefined);
    await waitFor("the old app to quit", 60_000, () => (running?.child.exitCode !== null ? true : null));
    await running.close();
    running = null;
    const relaunched = await waitFor(`${to} to restart`, 600_000, () => {
      const app = processesUnder(installDir).find(
        (p) => p.ExecutablePath?.toLowerCase() === exe.toLowerCase() && p.ProcessId !== oldPid && /--updated/.test(p.CommandLine ?? "") && !/--type=/.test(p.CommandLine ?? ""),
      );
      return app ?? null;
    });
    const installSeconds = (Date.now() - t) / 1000;
    const fileVersion = powershell(`(Get-Item -LiteralPath '${exe.replace(/'/g, "''")}').VersionInfo.ProductVersion`);
    if (fileVersion !== to) throw new Error(`the restarted executable is ${fileVersion}, expected ${to}`);
    // Its core runs with --update-shutdown only when the relaunched app is in test mode with its updater
    // active: proof that the installer restarted it with this test's environment, not the user's.
    const core = await waitFor("the restarted app's core", 120_000, () =>
      processesUnder(path.join(installDir, "resources", "core")).find((p) => p.ParentProcessId === relaunched.ProcessId) ?? null,
    );
    if (!/--update-shutdown/.test(core.CommandLine ?? "")) throw new Error("the restarted app is not in test mode (its core has no --update-shutdown)");
    killUnder(installDir);

    const hopLog = feedLog.slice(logStart);
    const setupName = path.basename(setups.get(to)!);
    const fullSize = statSync(setups.get(to)!).size;
    const installerBytes = hopLog.filter((e) => e.path === setupName).reduce((n, e) => n + e.bytes, 0);
    const ranged = hopLog.filter((e) => e.path === setupName && e.range).length;
    const blockmaps = hopLog.filter((e) => e.path.endsWith(".blockmap") && e.status === 200).map((e) => e.path);
    results.push(
      `hop ${from} -> ${to}: check ok, download ${downloadSeconds.toFixed(0)} s ` +
        `(${(installerBytes / 2 ** 20).toFixed(1)} of ${(fullSize / 2 ** 20).toFixed(1)} MiB, ` +
        `${ranged ? `differential: ${ranged} range requests, blockmaps ${blockmaps.join(", ")}` : "full download"}), ` +
        `core idle shutdown accepted, installer + restart ${installSeconds.toFixed(0)} s, ` +
        `restarted ${exeName} ${fileVersion} with test-mode core`,
    );
    log(results.at(-1)!);
  }

  // 4. The final version through the contract once more.
  const last = versions.at(-1)!;
  feedVersionDir = path.join(root, "feeds", last);
  running = await startInstalled(exe, profile);
  const info = await invoke<{ version: string }>(running.page, "app.info");
  await coreReady(running.page);
  const final = await waitFor("update.check", 60_000, async () => {
    let s = await invoke<UpdateStatus>(running!.page, "update.status");
    if (s.state === "idle" || s.state === "failed") s = await invoke<UpdateStatus>(running!.page, "update.check");
    return ["none", "available"].includes(s.state) ? s : null;
  });
  if (info.version !== last || final.state !== "none") throw new Error(`final app ${info.version}, update ${final.state}; expected ${last}, none`);
  results.push(`final: ${exeName} reports ${info.version} through app.info, core ready, update.check: none`);
  await running.close();
  await terminate(running.child, 10_000);
  running = null;
} catch (error) {
  console.error(error);
  failed = true;
} finally {
  if (running) {
    await running.close();
    await terminate(running.child, 10_000);
  }
  killUnder(installDir);
  const uninstaller = path.join(installDir, `Uninstall ${product}.exe`);
  if (existsSync(uninstaller)) {
    // _?= runs the uninstaller in place, so its exit means the uninstall finished.
    await runNsis(uninstaller, `/S _?=${installDir}`, 300_000).catch((error: unknown) => {
      console.error(error);
      failed = true;
    });
  }
  await new Promise<void>((resolve) => server.close(() => resolve()));
  server.closeAllConnections();
  for (const dir of [root, testUserData, testUpdaterCache]) rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 500 });
  rmSync(path.join(repoRoot, "build", "installer"), { recursive: true, force: true });
  const remaining = [testUninstallEntries(), ...[root, testUserData, testUpdaterCache].filter((d) => existsSync(d))].filter(Boolean);
  if (remaining.length) {
    console.error(`left behind: ${remaining.join(", ")}`);
    failed = true;
  }
  if (fingerprint() !== before) {
    console.error("a real KomaDirector folder changed during the test (see realPlaces)");
    failed = true;
  }
}
for (const line of results) log(line);
log(failed ? "FAILED" : "passed");
process.exit(failed ? 1 : 0);
