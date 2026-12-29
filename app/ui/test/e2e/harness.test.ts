import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";

const harnessUrl = pathToFileURL(path.join(import.meta.dirname, "harness.ts")).href;

test("startEnv closes its page server and temp dir when the core cannot start", async () => {
  // Give the child process its own temp directory so concurrent test files in run.mts
  // creating komadirector-ui-* folders in the shared OS temp dir cannot interfere.
  const childTemp = await mkdtemp(path.join(tmpdir(), "komadirector-harness-test-"));
  try {
    const script = `
      import { startEnv } from ${JSON.stringify(harnessUrl)};
      try {
        await startEnv();
        console.error("startEnv unexpectedly succeeded");
        process.exit(2);
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        if (!message.includes("core did not start")) {
          console.error("unexpected error:", message);
          process.exit(3);
        }
        console.log("rejected-as-expected");
      }
    `;
    const missingPython = path.join(childTemp, `komadirector-missing-python-${process.pid}-${Date.now()}.exe`);
    const child = spawn(process.execPath, ["--input-type=module", "-e", script], {
      env: {
        ...process.env,
        TEMP: childTemp,
        TMP: childTemp,
        TMPDIR: childTemp,
        KOMADIRECTOR_CORE_PYTHON: missingPython,
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk: Buffer) => { stdout += chunk.toString("utf8"); });
    child.stderr.on("data", (chunk: Buffer) => { stderr += chunk.toString("utf8"); });

    // Without closing the preview server, the child process's event loop stays alive and this times out.
    const exitCode = await new Promise<number | null>((resolve, reject) => {
      const timer = setTimeout(() => {
        child.kill();
        reject(new Error(`child process hung after startEnv failed (stdout=${stdout.trim()}, stderr=${stderr.trim()})`));
      }, 15_000);
      child.once("error", (error) => {
        clearTimeout(timer);
        reject(error);
      });
      child.once("exit", (code) => {
        clearTimeout(timer);
        resolve(code);
      });
    });

    assert.equal(exitCode, 0, `expected clean exit, got ${exitCode} (stdout=${stdout.trim()}, stderr=${stderr.trim()})`);
    assert.match(stdout, /rejected-as-expected/);

    const leftover = await readdir(childTemp);
    assert.deepEqual(leftover, [], "startEnv must remove its temp directory when startup fails");
  } finally {
    await rm(childTemp, { recursive: true, force: true, maxRetries: 5 });
  }
});
