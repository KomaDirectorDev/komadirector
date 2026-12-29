// A `--probe` whose reader is gone ends by itself: its whole process tree exits, and Electron's
// blocking "A JavaScript error occurred in the main process" box is never opened. The runtime's window is
// never shown, and no-dialog.ts turns the error box into a file, so nothing appears on screen even when
// these tests fail.
import { build } from "esbuild";
import assert from "node:assert/strict";
import { type ChildProcess, execFileSync, spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, afterEach, before, test } from "node:test";

const entry = path.resolve(import.meta.dirname, "../dist/main.cjs");
const electron = createRequire(import.meta.url)("electron") as unknown as string;
/** Longer than a probe takes on a busy machine, so only a runtime that hangs reaches it. */
const EXIT_TIMEOUT_MS = 30_000;
let dir: string;
let hook: string;

before(async () => {
  dir = mkdtempSync(path.join(tmpdir(), "komadirector-probe-exit-"));
  hook = path.join(dir, "no-dialog.cjs");
  await build({ bundle: true, platform: "node", format: "cjs", external: ["electron"], logLevel: "warning",
    entryPoints: [path.join(import.meta.dirname, "no-dialog.ts")], outfile: hook });
});

/**
 * The running processes this file started: only their command lines name its temporary folder, as the
 * profile (Chromium passes it on to its child processes). Other Electron processes are never matched.
 */
function ownProcesses(): number[] {
  let rows: { pid: number; command: string }[];
  if (process.platform === "win32") {
    const json = execFileSync(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-Command",
        "Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"],
      { encoding: "utf8", windowsHide: true, maxBuffer: 64 * 1024 * 1024 },
    );
    rows = (JSON.parse(json) as { ProcessId: number; CommandLine: string | null }[]).map((row) => ({ pid: row.ProcessId, command: row.CommandLine ?? "" }));
  } else {
    rows = execFileSync("ps", ["-A", "-ww", "-o", "pid=,args="], { encoding: "utf8", maxBuffer: 64 * 1024 * 1024 })
      .split("\n")
      .map((line) => /^\s*(\d+)\s+(.*)$/.exec(line))
      .filter((match) => match !== null)
      .map((match) => ({ pid: Number(match[1]), command: match[2]! }));
  }
  const name = path.basename(dir);
  return rows.filter((row) => row.pid !== process.pid && row.command.includes(name)).map((row) => row.pid);
}

function killOwnProcesses(): void {
  for (const pid of ownProcesses()) {
    try {
      process.kill(pid, "SIGKILL");
    } catch {
      // Already gone.
    }
  }
}

afterEach(killOwnProcesses);
after(() => {
  killOwnProcesses();
  rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
});

/** The command line of a probe with its own profile, and the environment that catches its error box. */
function probeCommand(name: string, ...more: string[]): { args: string[]; env: NodeJS.ProcessEnv; box: string } {
  const box = path.join(dir, `${name}.dialog.txt`);
  const env: NodeJS.ProcessEnv = { ...process.env, KOMADIRECTOR_TEST_DIALOG_FILE: box };
  delete env.ELECTRON_RUN_AS_NODE; // Electron, never plain Node
  const sandbox = process.platform === "linux" ? ["--no-sandbox"] : [];
  return { args: [...sandbox, "-r", hook, entry, "--probe", "--profile", path.join(dir, name), ...more], env, box };
}

const boxText = (box: string): string => (existsSync(box) ? readFileSync(box, "utf8") : "");

/** The exit code, once the output is read to its end; null when the process did not exit in time. */
function exitCode(child: ChildProcess): Promise<number | null> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => resolve(null), EXIT_TIMEOUT_MS);
    child.once("error", reject);
    child.once("close", (code) => {
      clearTimeout(timer);
      resolve(code);
    });
  });
}

/** Waits until no process of this file runs, and checks that none opened the error box meanwhile. */
async function assertTreeEnds(box: string): Promise<void> {
  const deadline = Date.now() + EXIT_TIMEOUT_MS;
  let left = ownProcesses();
  while (left.length > 0 && Date.now() < deadline && !existsSync(box)) {
    await new Promise((resolve) => setTimeout(resolve, 250));
    left = ownProcesses();
  }
  assert.equal(boxText(box), "", "the runtime opened Electron's error box");
  assert.deepEqual(left, [], "processes of the probe were left running");
}

test("a probe whose stdout was closed ends without an error box", async () => {
  const { args, env, box } = probeCommand("closed-stdout");
  const child = spawn(electron, args, { stdio: ["ignore", "pipe", "ignore"], windowsHide: true, env });
  const exited = exitCode(child);
  child.stdout.destroy();
  assert.notEqual(await exited, null, `the probe did not exit; error box: ${boxText(box)}`);
  await assertTreeEnds(box);
});

for (const [name, more] of [
  ["parent-gone", []],
  ["parent-gone-pid", ["--parent-pid", "<pid>"]],
] as const) {
  test(`a probe whose parent exited ends with its process tree, ${more.length ? "with": "without"} --parent-pid`, async () => {
    const { args, env, box } = probeCommand(name, ...more);
    const parent = spawn(process.execPath, [path.join(import.meta.dirname, "leaving-parent.ts"), electron, ...args], {
      stdio: ["ignore", "ignore", "inherit"],
      windowsHide: true,
      env,
    });
    assert.equal(await exitCode(parent), 0, "the parent did not start the probe");
    await assertTreeEnds(box);
  });
}

test("an uncaught exception is reported as an error event and ends the runtime, without an error box", async () => {
  const { args, env, box } = probeCommand("uncaught");
  const child = spawn(electron, args, { stdio: ["ignore", "pipe", "ignore"], windowsHide: true, env: { ...env, KOMADIRECTOR_TEST_THROW: "1" } });
  let stdout = "";
  child.stdout.on("data", (chunk: Buffer) => (stdout += chunk.toString()));
  assert.equal(await exitCode(child), 1, `error box: ${boxText(box)}`);
  assert.match(stdout, /"event":"error","message":"unexpected error: thrown by the test"/);
  await assertTreeEnds(box);
});
