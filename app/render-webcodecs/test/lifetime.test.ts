// The render runtime never outlives the core. A real core with the installed
// `render.webcodecs` plugin starts a long export; while the runtime (dist/main.cjs, never shown) is
// rendering, the core is stopped the way the app stops it at quit (gracefully: the render is
// recorded as cancelled), or killed as in a crash. Every
// process the core had started must be gone shortly after, and no partial video may be left in
// the job's `runs/` folder. Needs what plugin-path.test.ts needs: the core's environment with the
// plugin installed (core/.venv or KOMADIRECTOR_CORE_PYTHON) and a built runtime.
import { CoreProcess, developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { PNG } from "pngjs";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
let dir: string;

before(() => {
  dir = mkdtempSync(path.join(tmpdir(), "komadirector-lifetime-"));
});

after(() => {
  rmSync(dir, { recursive: true, force: true, maxRetries: 5 });
});

interface Proc {
  pid: number;
  ppid: number;
  name: string;
}

/** Every process on the machine with its parent: enough to walk the core's process tree. */
function processes(): Proc[] {
  if (process.platform === "win32") {
    const json = execFileSync(
      "powershell.exe",
      [
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name | ConvertTo-Json -Compress",
      ],
      { encoding: "utf8", windowsHide: true, maxBuffer: 64 * 1024 * 1024 },
    );
    const rows = JSON.parse(json) as { ProcessId: number; ParentProcessId: number; Name: string }[];
    return rows.map((row) => ({ pid: row.ProcessId, ppid: row.ParentProcessId, name: row.Name }));
  }
  const text = execFileSync("ps", ["-A", "-o", "pid=,ppid=,comm="], { encoding: "utf8" });
  return text
    .split("\n")
    .map((line) => line.trim().match(/^(\d+)\s+(\d+)\s+(.*)$/))
    .filter((match): match is RegExpMatchArray => match !== null)
    .map((match) => ({ pid: Number(match[1]), ppid: Number(match[2]), name: match[3]! }));
}

function descendants(root: number): Proc[] {
  const all = processes();
  const found: Proc[] = [];
  const parents = new Set([root]);
  for (let grew = true; grew; ) {
    grew = false;
    for (const proc of all) {
      if (parents.has(proc.ppid) && !parents.has(proc.pid)) {
        parents.add(proc.pid);
        found.push(proc);
        grew = true;
      }
    }
  }
  return found;
}

function alive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return (e as NodeJS.ErrnoException).code === "EPERM";
  }
}

function png(file: string, rgb: [number, number, number]): string {
  const image = new PNG({ width: 96, height: 96 });
  for (let i = 0; i < 96 * 96; i++) image.data.set([...rgb, 255], i * 4);
  writeFileSync(file, PNG.sync.write(image));
  return file;
}

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * The opening a change names (strict W: the core refuses a change that names none, 428): the one open now,
 * `none` when no project is open. A test that sets up its project through the API acts on whatever is open.
 */
async function openingNow(baseUrl: string, token: string): Promise<string> {
  const response = await fetch(`${baseUrl}/project`, { headers: { Authorization: `Bearer ${token}` } });
  const header = response.headers.get("X-Project-Opening");
  if (header) return header;
  if (!response.ok) return "none";
  return ((await response.json()) as { opening: string }).opening;
}

/**
 * Starts a core, opens a project of many cuts and starts a full-size export, then waits until the
 * runtime has started rendering. Returns the core, the job's folder and the runtime's processes.
 */
async function renderInProgress(name: string): Promise<{ core: CoreProcess; folder: string; jobId: string; runtime: Proc[] }> {
  // No automatic restart: a restarted core would only blur what is left of the first one.
  const core = new CoreProcess({
    ...developmentCore(coreDir),
    env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, `${name}-config`) },
    maxRestarts: 0,
  });
  const status = await core.start();
  assert.equal(status.state, "ready", status.message ?? "");
  assert.ok(status.endpoint);
  const { baseUrl, token } = status.endpoint;
  const api = async <T>(method: string, url: string, body?: unknown): Promise<T> => {
    const opening = method === "GET" ? {} : { "X-Project-Opening": await openingNow(baseUrl, token) };
    const response = await fetch(`${baseUrl}${url}`, {
      method,
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", ...opening },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    const text = await response.text();
    assert.ok(response.ok, `${method} ${url}: ${response.status} ${text}`);
    return JSON.parse(text) as T;
  };
  const health = await api<{ status: string; message: string }>("GET", "/plugins/render.webcodecs/health");
  assert.equal(health.status, "ok", health.message);

  const folder = path.join(dir, name);
  await api("POST", "/project/create", { folder });
  // Enough full-size frames that the render is still running when the core goes away.
  const files = Array.from({ length: 24 }, (_, i) => png(path.join(dir, `${name}-${i}.png`), [(i * 40) % 255, 90, 200 - i * 5]));
  await api("POST", "/cuts/import", { files });
  await api("POST", "/timeline/build", { folder });
  const job = await api<{ id: string }>("POST", "/timeline/export", { folder, pluginId: "render.webcodecs" });

  const corePid = core.pid;
  assert.ok(corePid);
  const deadline = Date.now() + 60_000;
  for (;;) {
    const state = await api<{ state: string; progress?: number; error: string | null }>("GET", `/jobs/${job.id}`);
    assert.ok(state.state === "queued" || state.state === "running", `the export ended early: ${state.state} ${state.error ?? ""}`);
    const runtime = descendants(corePid).filter((proc) => /electron/i.test(proc.name));
    // Rendering once the job reports progress and the runtime is running.
    if (runtime.length > 0 && (state.progress ?? 0) > 0) return { core, folder, jobId: job.id, runtime };
    assert.ok(Date.now() < deadline, "the render runtime did not start rendering in time");
    await sleep(200);
  }
}

async function assertGone(runtime: Proc[], folder: string, jobId: string): Promise<void> {
  const deadline = Date.now() + 15_000;
  while (runtime.some((proc) => alive(proc.pid)) && Date.now() < deadline) await sleep(250);
  const left = runtime.filter((proc) => alive(proc.pid));
  for (const proc of left) {
    try {
      process.kill(proc.pid, "SIGKILL");
    } catch {
      // Already gone.
    }
  }
  assert.deepEqual(left, [], "the render runtime outlived the core");
  const runFolder = path.join(folder, "runs", jobId);
  const partial = existsSync(runFolder) ? readdirSync(runFolder).filter((file) => file.endsWith(".part")) : [];
  assert.deepEqual(partial, [], "a partial video was left in the run folder");
}

test("quitting the app during a render stops the render runtime and records the render as cancelled", async () => {
  const { core, folder, jobId, runtime } = await renderInProgress("quit");
  assert.equal(core.saving, false, "no Save as is in progress");
  // What the shell does at quit (main.ts `before-quit`): stop the core. It shuts down gracefully
  //: the render job is cancelled through the normal path before the core exits.
  assert.equal(await core.stop(), "graceful");
  await assertGone(runtime, folder, jobId);
  const record = path.join(folder, "runs", `${jobId}.json`);
  assert.ok(existsSync(record), "the render's run record was written at quit");
  assert.equal((JSON.parse(readFileSync(record, "utf-8")) as { state: string }).state, "cancelled");
});

test("a core crash during a render stops the render runtime", async () => {
  const { core, folder, jobId, runtime } = await renderInProgress("crash");
  const pid = core.pid;
  assert.ok(pid);
  process.kill(pid, "SIGKILL");
  try {
    await assertGone(runtime, folder, jobId);
  } finally {
    await core.stop();
  }
});
