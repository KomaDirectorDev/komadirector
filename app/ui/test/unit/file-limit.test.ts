// The limit for a UI test file that does not end (test/e2e/file-limit.mts).
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { pathToFileURL } from "node:url";

const limit = pathToFileURL(path.join(import.meta.dirname, "../e2e/file-limit.mts")).href;

describe("a UI test file that does not end", () => {
  let folder: string;
  before(() => {
    folder = mkdtempSync(path.join(tmpdir(), "komadirector-file-limit-"));
  });
  after(() => rmSync(folder, { recursive: true, force: true }));

  /** Runs `source` as a test file the way run.mts does. */
  const run = (name: string, source: string, limitMs: number) => {
    const file = path.join(folder, name);
    writeFileSync(file, source);
    const env: NodeJS.ProcessEnv = { ...process.env, KOMADIRECTOR_UI_FILE_LIMIT_MS: String(limitMs) };
    delete env.NODE_TEST_CONTEXT; // this test runs in node:test itself
    const { status, stdout } = spawnSync(process.execPath, ["--test", "--test-reporter=spec", "--import", limit, file], { env, encoding: "utf8", timeout: 60_000 });
    return { status, stdout };
  };

  test("is stopped after its tests, and the message names it and what was open", () => {
    const { status, stdout } = run("left-open.test.mts", `
      import { spawn } from "node:child_process";
      import { createServer } from "node:http";
      import { test } from "node:test";
      test("passes", () => {
        createServer().listen(0, "127.0.0.1");
        spawn(process.execPath, ["-e", "process.stdin.resume()", "secret-argument"], { stdio: ["pipe", "ignore", "ignore"] });
      });
    `, 3_000);
    assert.equal(status, 1, stdout);
    assert.match(stdout, /left-open\.test\.mts did not end within 3 s and is stopped\. Open: .*TCPServerWrap.*Programs still running: node/);
    assert.doesNotMatch(stdout, /secret-argument/);
  });

  test("the limit does not hold back a file that ends", () => {
    const { status, stdout } = run("ends.test.mts", `
      import { test } from "node:test";
      test("passes", () => {});
    `, 600_000);
    assert.equal(status, 0, stdout);
    assert.doesNotMatch(stdout, /did not end/);
  });
});
