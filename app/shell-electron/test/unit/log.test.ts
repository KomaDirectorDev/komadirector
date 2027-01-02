// The shell's log file: line format, levels, per-run files, rotation, redaction, one line per
// record, failures that never throw, and the renderer's budget.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { appendFile, mkdtemp, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import {
  FLUSH_DELAY_MS,
  FileLogger,
  MAX_QUEUED,
  MAX_RECORD_CHARS,
  RendererBudget,
  consoleSource,
  lifetimeFileName,
  parseLevel,
  prune,
  rendererRecord,
  timestamp,
  writeRendererRecord,
} from "../../src/log.ts";
import { REDACTED, registerSecret } from "../../src/redact.ts";

describe("FileLogger", () => {
  let dir: string;
  before(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "komadirector-log-"));
  });
  after(async () => {
    await rm(dir, { recursive: true, force: true });
  });
  const read = async (logger: FileLogger): Promise<string[]> => {
    await logger.flush();
    return existsSync(logger.file) ? readFileSync(logger.file, "utf8").trimEnd().split("\n") : [];
  };

  test("writes time, level, source, module, context and message; creates the folder", async () => {
    const logger = new FileLogger({ dir: path.join(dir, "a", "logs") });
    assert.match(path.basename(logger.file), /^shell-\d{8}-\d{6}-\d+\.log$/);
    logger.for("main").info("starting");
    logger.write("warning", "renderer", "frame/TopBar", "slow", { project: "book", job: "j1" });
    const [first, second] = await read(logger);
    assert.match(first!, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d INFO {4}shell-main main: starting$/);
    assert.match(second!, / WARNING renderer frame\/TopBar \[project=book job=j1\]: slow$/);
  });

  test("writes off the caller's turn, then on its own", async () => {
    const logger = new FileLogger({ dir: path.join(dir, "async") });
    logger.for("main").info("later");
    assert.equal(existsSync(logger.file), false);
    await new Promise((resolve) => setTimeout(resolve, 200));
    assert.ok(readFileSync(logger.file, "utf8").includes("later"));
  });

  test("drops lines below its level", async () => {
    const logger = new FileLogger({ dir: path.join(dir, "b"), level: "warning" });
    logger.for("main").info("hidden");
    logger.for("main").debug("hidden too");
    logger.for("main").error("shown");
    assert.deepEqual((await read(logger)).map((l) => l.split(": ").at(-1)), ["shown"]);
  });

  test("caps the file in bytes with one older copy (multi-byte text too)", async () => {
    const folder = path.join(dir, "c");
    const logger = new FileLogger({ dir: folder, maxBytes: 1_000 });
    for (let i = 0; i < 100; i++) logger.for("main").info(`line ${String(i).padStart(3, "0")} ${"€".repeat(30)}`);
    assert.ok((await read(logger)).at(-1)!.includes("line 099"));
    const name = path.basename(logger.file);
    assert.deepEqual(readdirSync(folder).sort(), [name, `${name}.1`]);
    for (const f of readdirSync(folder)) assert.ok(readFileSync(path.join(folder, f)).length <= 1_000, f);
  });

  test("a failed rotation stops growth, drops and says how many once it works again", async () => {
    const folder = path.join(dir, "locked");
    const logger = new FileLogger({ dir: folder, maxBytes: 600 });
    for (let i = 0; i < 5; i++) logger.for("main").info(`fill ${"x".repeat(60)}`);
    await logger.flush();
    // A folder holds the copy's name: rmSync without `recursive` and the rename both fail.
    const copy = `${logger.file}.1`;
    rmSync(copy, { force: true });
    mkdirSync(path.join(copy, "inner"), { recursive: true });
    for (let i = 0; i < 30; i++) logger.for("main").info(`more ${"y".repeat(60)}`);
    await logger.flush();
    assert.ok(readFileSync(logger.file).length <= 600);
    assert.ok(logger.dropped > 0);
    rmSync(copy, { recursive: true, force: true });
    (logger as unknown as { retryAt: number }).retryAt = 0;
    logger.for("main").info("after the lock");
    // The new lines may have rotated the file once more: read both.
    const lines = (await read(logger)).join("\n");
    const text = `${existsSync(`${logger.file}.1`) ? readFileSync(`${logger.file}.1`, "utf8") : ""}${lines}`;
    assert.match(text, /\d+ records dropped/);
    assert.ok(text.includes("after the lock"));
  });

  test("a file removed near the cap is created again instead of failing rotation", async () => {
    const folder = path.join(dir, "near-cap");
    const logger = new FileLogger({ dir: folder, maxBytes: 600 });
    for (let i = 0; i < 6; i++) logger.for("main").info(`fill ${"x".repeat(60)}`);
    await logger.flush();
    rmSync(folder, { recursive: true, force: true });
    logger.for("main").info("after the folder was removed");
    assert.ok((await read(logger)).join("\n").includes("after the folder was removed"));
  });

  test("a drop notice that could not be written is counted again, not lost", async () => {
    const blocker = path.join(dir, "notice-file");
    writeFileSync(blocker, "x");
    const logger = new FileLogger({ dir: path.join(blocker, "logs") });
    for (let i = 0; i < 3; i++) {
      logger.for("main").info(`lost ${i}`);
      await logger.flush();
    }
    assert.equal(logger.dropped, 3);
  });

  test("quit waits for an append in flight; later lines follow it in order (R3-S1)", async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    let calls = 0;
    let active = 0;
    let overlapped = false;
    const logger = new FileLogger({
      dir: path.join(dir, "quit-in-flight"),
      fs: {
        appendFile: async (file, text, encoding) => {
          active++;
          if (active > 1) overlapped = true;
          try {
            if (calls++ === 0) await held; // the first chunk stays in flight
            await appendFile(file, text, encoding);
          } finally {
            active--;
          }
        },
      },
    });
    logger.for("main").info("first");
    const draining = logger.flush(); // the drain starts: the first append is held
    await new Promise((resolve) => setTimeout(resolve, 20));
    assert.equal(calls, 1);
    logger.for("main").info("second");
    let quitDone = false;
    const quit = logger.flush().then(() => {
      quitDone = true;
    });
    await new Promise((resolve) => setTimeout(resolve, 50));
    assert.equal(quitDone, false, "quit must not finish while an append is in flight");
    assert.equal(existsSync(logger.file), false, "nothing bypassed the held append");
    release();
    await Promise.all([draining, quit]);
    const lines = readFileSync(logger.file, "utf8").trimEnd().split("\n");
    assert.deepEqual(lines.map((l) => l.split(": ").at(-1)), ["first", "second"]);
    assert.equal(overlapped, false, "appends never overlap");
    assert.equal(logger.dropped, 0);
  });

  test("a flush timer that fires after its lines were written leaves the logger idle", async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    let calls = 0;
    const logger = new FileLogger({
      dir: path.join(dir, "late-timer"),
      fs: {
        appendFile: async (file, text, encoding) => {
          if (calls++ === 0) await held;
          await appendFile(file, text, encoding);
        },
      },
    });
    logger.for("main").info("first");
    await new Promise((resolve) => setTimeout(resolve, FLUSH_DELAY_MS + 30)); // the timer's drain holds "first"
    assert.equal(calls, 1);
    logger.for("main").info("second"); // a new timer; the running drain takes the line before it fires
    release();
    await new Promise((resolve) => setTimeout(resolve, FLUSH_DELAY_MS + 50)); // that timer fires on an empty queue
    assert.equal(logger.busy, false, "no settled drain is left behind");
    logger.for("main").info("third");
    await logger.flush();
    const lines = readFileSync(logger.file, "utf8").trimEnd().split("\n");
    assert.deepEqual(lines.map((l) => l.split(": ").at(-1)), ["first", "second", "third"]);
  });

  test("writes asynchronously without blocking, one append at a time", async () => {
    const logger = new FileLogger({ dir: path.join(dir, "async-many") });
    for (let i = 0; i < 500; i++) logger.for("main").info(`n${i}`);
    await logger.idle();
    const lines = readFileSync(logger.file, "utf8").trimEnd().split("\n");
    assert.equal(lines.length, 500);
    assert.ok(lines.at(-1)!.endsWith("n499"));
  });

  test("a removed folder is created again", async () => {
    const folder = path.join(dir, "gone");
    const logger = new FileLogger({ dir: folder });
    logger.for("main").info("first");
    await logger.flush();
    rmSync(folder, { recursive: true, force: true });
    logger.for("main").info("back again");
    assert.ok((await read(logger)).join("\n").includes("back again"));
  });

  test("each run has its own file and old runs are pruned", async () => {
    assert.notEqual(lifetimeFileName(new Date(), 1), lifetimeFileName(new Date(), 2));
    const folder = path.join(dir, "prune");
    const logger = new FileLogger({ dir: folder });
    logger.for("main").info("x");
    await logger.flush();
    for (let i = 0; i < 14; i++) writeFileSync(path.join(folder, `shell-20260101-0000${String(i).padStart(2, "0")}-1.log`), "x");
    writeFileSync(path.join(folder, "shell-20260101-000000-1.log.1"), "x");
    writeFileSync(path.join(folder, "core-20260101-000000-1.log"), "x");
    prune(folder, "shell-", 3);
    const left = readdirSync(folder).sort();
    assert.equal(left.filter((n) => n.startsWith("shell-")).length, 3);
    assert.ok(left.includes(path.basename(logger.file)) && left.includes("core-20260101-000000-1.log"));
    assert.ok(!left.includes("shell-20260101-000000-1.log.1"));
  });

  test("pruning is best effort, prunes orphaned copies and orders same-second runs by time", async () => {
    const folder = path.join(dir, "prune2");
    mkdirSync(folder, { recursive: true });
    writeFileSync(path.join(folder, "shell-20250101-000000-1.log.1"), "x"); // a copy without its file
    mkdirSync(path.join(folder, "shell-20240101-000000-1.log")); // a folder: never deleted, never throws
    for (let i = 0; i < 3; i++) writeFileSync(path.join(folder, `shell-20260101-00000${i}-1.log`), "x");
    assert.doesNotThrow(() => prune(folder, "shell-", 3));
    const left = readdirSync(folder);
    assert.ok(!left.includes("shell-20250101-000000-1.log.1") && left.includes("shell-20240101-000000-1.log"));

    writeFileSync(path.join(folder, "shell-20270101-000000-9.log"), "x");
    utimesSync(path.join(folder, "shell-20270101-000000-9.log"), 1, 1);
    writeFileSync(path.join(folder, "shell-20270101-000000-10.log"), "x");
    prune(folder, "shell-", 1);
    assert.deepEqual(readdirSync(folder).filter((n) => n.startsWith("shell-2027")), ["shell-20270101-000000-10.log"]);
  });

  test("redacts registered secrets and credential shapes before writing", async () => {
    registerSecret("stored-secret-value-42");
    const logger = new FileLogger({ dir: path.join(dir, "e") });
    logger.write("error", "renderer", "settings", "failed with stored-secret-value-42 and Authorization: Bearer abcdefghijkl");
    const text = (await read(logger)).join("\n");
    assert.ok(!text.includes("stored-secret-value-42") && !text.includes("abcdefghijkl"), text);
    assert.ok(text.includes(REDACTED));
  });

  test("redacts the whole record before cutting it", async () => {
    registerSecret("cut-boundary-shell-0042");
    const logger = new FileLogger({ dir: path.join(dir, "f") });
    logger.for("main").info(`${"y".repeat(MAX_RECORD_CHARS - 80)}cut-boundary-shell-0042${"z".repeat(500)}`);
    const line = (await read(logger))[0]!;
    assert.ok(line.endsWith("… (truncated)") && line.length <= MAX_RECORD_CHARS + 20);
    assert.ok(!line.includes("cut-bou"), "no prefix of the secret survives the cut");
  });

  test("one record is one physical line", async () => {
    const logger = new FileLogger({ dir: path.join(dir, "g") });
    logger.write("info", "renderer", "x", "first\nINFO    shell-main fake: forged\r\u001b[31mred\u2028end");
    const lines = await read(logger);
    assert.equal(lines.length, 1);
    assert.ok(lines[0]!.includes("first\\nINFO") && lines[0]!.includes("\\r\\x1b[31mred\\u2028end"), lines[0]);
  });

  test("a flood is bounded and counted", async () => {
    const logger = new FileLogger({ dir: path.join(dir, "flood") });
    for (let i = 0; i < MAX_QUEUED + 500; i++) logger.for("main").info(`n${i}`);
    assert.equal(logger.dropped, 500);
    const lines = await read(logger);
    assert.equal(lines.length, MAX_QUEUED + 1);
    assert.match(lines[0]!, /500 records dropped/);
  });

  test("a folder that cannot be created loses the line but never throws", async () => {
    const blocker = path.join(dir, "file");
    writeFileSync(blocker, "x");
    const logger = new FileLogger({ dir: path.join(blocker, "logs") });
    logger.for("main").error("lost");
    await assert.doesNotReject(logger.flush());
    assert.equal(existsSync(path.join(blocker, "logs")), false);
    assert.equal(logger.dropped, 1);
  });
});

describe("RendererBudget", () => {
  test("limits records per sender and in total, per window, and counts what it refuses", () => {
    let now = 0;
    const budget = new RendererBudget({ windowMs: 1_000, perSenderRecords: 3, totalRecords: 5, now: () => now });
    assert.deepEqual([1, 1, 1, 1].map(() => budget.take(1, 10)), [true, true, true, false]);
    assert.deepEqual([2, 2, 2].map(() => budget.take(2, 10)), [true, true, false]);
    assert.equal(budget.takeDropped(), 2);
    assert.equal(budget.takeDropped(), 0);
    now = 1_000;
    assert.equal(budget.take(1, 10), true);
  });

  test("limits bytes per sender and in total", () => {
    const budget = new RendererBudget({ perSenderBytes: 300, totalBytes: 1_000 });
    assert.equal(budget.take(1, 300), true);
    assert.equal(budget.take(1, 1), false);
    assert.equal(budget.take(2, 300), true);
    assert.equal(budget.take(3, 300), true);
    assert.equal(budget.take(4, 300), false); // 1200 bytes would exceed the total
  });

  test("a record is charged the exact bytes its line takes in the file", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "komadirector-budget-"));
    try {
      const logger = new FileLogger({ dir });
      const charged: number[] = [];
      const admit = (bytes: number) => (charged.push(bytes), true);
      // Escapes, multi-byte text, context ids, a redaction and a cut: each changes the line's size.
      const free = { module: "test/budget", project: "€-project", job: "job-1" };
      writeRendererRecord(logger, { level: "warning", event: "project.command-failed", error: "TypeError", message: "€\u0001\u2028 Authorization: Bearer abcdefghijkl", ...free }, true, admit);
      writeRendererRecord(logger, { level: "warning", event: "project.command-failed", message: "x".repeat(MAX_RECORD_CHARS + 50) }, true, admit);
      writeRendererRecord(logger, { level: "warning", event: "project.command-failed", error: "TypeError", ...free }, false, admit);
      logger.write("error", "renderer", "console", "console error at app.js:1", {}, admit);
      await logger.flush();
      const size = (await stat(logger.file)).size;
      assert.equal(charged.length, 4);
      assert.equal(charged.reduce((a, b) => a + b, 0), size);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test("a record the budget refuses is not written, and one below the level is not charged", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "komadirector-budget-"));
    try {
      const logger = new FileLogger({ dir, level: "warning" });
      const charged: number[] = [];
      assert.equal(logger.write("info", "renderer", "console", "below the level", {}, (b) => (charged.push(b), true)), false);
      assert.equal(logger.write("error", "renderer", "console", "refused-marker", {}, () => false), false);
      assert.equal(logger.write("error", "renderer", "console", "admitted-marker", {}, () => true), true);
      await logger.flush();
      const text = await readFile(logger.file, "utf8");
      assert.deepEqual(charged, []);
      assert.ok(!text.includes("refused-marker") && text.includes("admitted-marker"), text);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe("renderer text", () => {
  test("default logs keep the closed event and its typed fields only, in the shell's words (R3-B1)", () => {
    const free = { module: "C:/Users/x/frame", message: "C:\\Users\\x\\book said \"hi\"", project: "C:\\Users\\x\\book", job: "private-job" };
    const off = rendererRecord({ level: "warning", event: "project.command-failed", error: "TypeError", ...free }, false);
    assert.deepEqual(off, { module: "project.command-failed", message: "a project command failed (TypeError)", context: {} });
    assert.equal(rendererRecord({ level: "info", event: "project.command-failed" }, false).message, "a project command failed");
    // Which command was not run, and why, are typed too.
    const notRun = rendererRecord({ level: "info", event: "project.command-not-run", command: "project.close", reason: "busy", ...free }, false);
    assert.equal(notRun.message, "a project command the user chose was not run (project.close, busy)");
    const on = rendererRecord({ level: "warning", event: "project.command-failed", error: "TypeError", ...free }, true);
    assert.equal(on.message, `a project command failed (TypeError) in ${free.module}: ${free.message}`);
    assert.deepEqual(on.context, { project: free.project, job: free.job });
  });

  test("a default renderer record in the file holds no free text", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "komadirector-renderer-"));
    try {
      const logger = new FileLogger({ dir });
      const record = rendererRecord(
        { level: "warning", event: "project.command-failed", error: "other", module: "C:/Users/x", message: "private prose", project: "C:\\Users\\x", job: "j" },
        false,
      );
      logger.write("warning", "renderer", record.module, record.message, record.context);
      await logger.flush();
      const text = readFileSync(logger.file, "utf8");
      assert.match(text, / WARNING renderer project\.command-failed: a project command failed \(other\)\n$/);
      assert.ok(!text.includes("Users") && !text.includes("private prose"), text);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test("a console source is a plain file name or `page`", () => {
    assert.equal(consoleSource("komadirector://app/assets/index-abc.js?token=x#frag"), "index-abc.js");
    assert.equal(consoleSource("C:\\Users\\x\\app.js"), "app.js");
    assert.equal(consoleSource(""), "page");
    assert.equal(consoleSource("https://h/x/?q=a b"), "page");
  });
});

test("parseLevel and timestamp", () => {
  assert.equal(parseLevel(" WARN "), "warning");
  assert.equal(parseLevel("debug"), "debug");
  assert.equal(parseLevel("verbose"), undefined);
  assert.equal(parseLevel(3), undefined);
  assert.match(timestamp(new Date(2026, 0, 2, 3, 4, 5, 6)), /^2026-01-02T03:04:05\.006[+-]\d\d:\d\d$/);
});
