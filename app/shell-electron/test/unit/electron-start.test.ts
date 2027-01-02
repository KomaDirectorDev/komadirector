// A start that fails is told to whoever asked for it, and leaves no other error behind. Every "app" here is a
// program that ends before Playwright's debugger is connected, so no Electron runs and nothing can show a window.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { until } from "../app-driver.ts";
import { AppEnded, launch } from "../launch.ts";

describe("a start that fails", () => {
  const unowned: string[] = [];
  const note = (error: unknown): void => void unowned.push(String(error));
  // Made-up faults are not counted among the suite's own starts.
  const counted = process.env.KOMADIRECTOR_STARTS_FILE;
  let dir: string;
  before(async () => {
    delete process.env.KOMADIRECTOR_STARTS_FILE;
    dir = await mkdtemp(path.join(tmpdir(), "komadirector-electron-start-"));
    process.on("unhandledRejection", note);
  });
  after(async () => {
    if (counted !== undefined) process.env.KOMADIRECTOR_STARTS_FILE = counted;
    process.off("unhandledRejection", note);
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  });

  /** Starts `executable` and returns how the start failed, once every error it leaves behind has shown. */
  const failure = async (executable: string): Promise<unknown> => {
    const error = await launch({}, { executable }).then(() => null, (e: unknown) => e);
    await sleep(200);
    return error;
  };

  test("an app that ends before the debugger listens: every start gets its own error, and nobody else does", async () => {
    // Node does not know --remote-debugging-port and ends with exit code 9.
    for (const error of await Promise.all([failure(process.execPath), failure(process.execPath)])) {
      assert.ok(error instanceof AppEnded, String(error));
      assert.equal(error.exitCode, 9);
      assert.match(error.message, /Process failed to launch!/);
    }
    assert.deepEqual(unowned, []);
  });

  test("an app that ends while the debugger connects", { skip: process.platform !== "win32" }, async () => {
    const executable = path.join(dir, "ends.cmd");
    await writeFile(executable, "@echo Debugger listening on ws://127.0.0.1:9/x 1>&2\r\n@exit /b 7\r\n");
    const error = await failure(executable);
    assert.ok(error instanceof Error, String(error));
    assert.deepEqual(unowned, []);
  });

  test("an app that is stopped on purpose before the debugger listens", { skip: process.platform !== "win32" }, async () => {
    const [executable, waits, started] = ["waits.cmd", "waits.cjs", "started"].map((name) => path.join(dir, name)) as [string, string, string];
    await writeFile(waits, `require("node:fs").writeFileSync(${JSON.stringify(started)}, String(process.pid)); setInterval(() => {}, 1000);`);
    await writeFile(executable, `@"${process.execPath}" "${waits}"\r\n`);
    const starting = failure(executable);
    const pid = await until(() => readFile(started, "utf8").catch(() => ""), (text) => text !== "", "the program to start", 30_000);
    process.kill(Number(pid));
    const error = await starting;
    assert.ok(error instanceof Error, String(error));
    assert.deepEqual(unowned, []);
  });

  test("a program that does not exist", async () => {
    assert.ok((await failure(path.join(dir, "missing.exe"))) instanceof Error);
    assert.deepEqual(unowned, []);
  });
});

/** Runs `lines` as a plain script, as product-check.ts runs at night: an error without an owner ends it at once. */
async function script(...lines: string[]): Promise<{ code: number | null; output: string }> {
  // Made-up faults are not counted among the suite's own starts.
  const env = { ...process.env, KOMADIRECTOR_STARTS_FILE: undefined, NODE_OPTIONS: undefined, NODE_TEST_CONTEXT: undefined };
  const child = spawn(process.execPath, ["--input-type=module", "-e", lines.join("\n")], { env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
  let output = "";
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (chunk: Buffer) => (output += chunk.toString()));
  const code = await new Promise<number | null>((resolve) => child.once("close", resolve));
  return { code, output };
}

const load = (name: string, file: string): string => `import { ${name} } from ${JSON.stringify(pathToFileURL(path.join(import.meta.dirname, "..", file)).href)};`;

test("the product check counts a start that fails and goes on", async () => {
  const { code, output } = await script(
    load("flowOnce", "product-check.ts"),
    'console.log("flow: " + JSON.stringify(await flowOnce("cpu", { executable: process.execPath })));',
    "process.exit(0);",
  );
  assert.equal(code, 0, output);
  assert.match(output, /^flow: \{"outcome":"failed","step":"start"\}$/m);
});

test("any other error without an owner is still seen while an app starts", async () => {
  const { code, output } = await script(
    load("startElectron", "electron-start.ts"),
    'const starting = startElectron({ executablePath: process.execPath }).catch(() => undefined);',
    'void Promise.reject(new Error("somebody else\'s"));',
    "await starting;",
  );
  assert.equal(code, 1, output);
  assert.match(output, /somebody else's/);
});
