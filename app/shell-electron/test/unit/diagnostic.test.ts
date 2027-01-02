// The shell's diagnostic logging mode: applied at once on refresh, never overwritten by
// a stale read, kept when the setting cannot be read, and fixed by the environment variable.
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { DiagnosticMode, type SettingRead, readStoredSetting } from "../../src/diagnostic.ts";

/** A reader whose answers the test hands out one by one, in any order. */
function heldReads(): { read: () => Promise<SettingRead>; answer: (index: number, read: SettingRead) => void } {
  const pending: ((read: SettingRead) => void)[] = [];
  return {
    read: () => new Promise((resolve) => pending.push(resolve)),
    answer: (index, read) => pending[index]!(read),
  };
}

test("refresh applies the stored setting at once and reports it", async () => {
  let stored: unknown = true;
  const changes: boolean[] = [];
  const mode = new DiagnosticMode({
    env: undefined,
    initial: true,
    read: async () => ({ found: true, value: stored }),
    onChange: (on) => changes.push(on),
  });
  assert.equal(mode.on, true);
  stored = false;
  assert.equal(await mode.refresh(), false);
  assert.equal(mode.on, false);
  assert.deepEqual(changes, [false]);
});

test("a read that started earlier never overwrites a later one", async () => {
  const reads = heldReads();
  const mode = new DiagnosticMode({ env: undefined, initial: true, read: reads.read });
  const poll = mode.refresh(); // the timer's read: started before the setting changed
  const asked = mode.refresh(); // log.mode after the change
  reads.answer(1, { found: true, value: false });
  assert.equal(await asked, false);
  reads.answer(0, { found: true, value: true }); // the stale read finishes last
  assert.equal(await poll, false);
  assert.equal(mode.on, false);
});

test("a failed read keeps the mode in effect", async () => {
  const mode = new DiagnosticMode({ env: undefined, initial: true, read: async () => ({ found: false }) });
  assert.equal(await mode.refresh(), true);
});

test("the environment variable decides and the setting is never read", async () => {
  let reads = 0;
  const read = async (): Promise<SettingRead> => {
    reads++;
    return { found: true, value: false };
  };
  assert.equal(await new DiagnosticMode({ env: " ON ", initial: false, read }).refresh(), true);
  assert.equal(await new DiagnosticMode({ env: "0", initial: true, read }).refresh(), false);
  assert.equal(reads, 0);
});

test("readStoredSetting reads settings.json values and says when it cannot", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-diagnostic-"));
  try {
    const file = path.join(dir, "settings.json");
    assert.deepEqual(await readStoredSetting("logging.diagnostic", file), { found: false });
    await writeFile(file, JSON.stringify({ version: 1, values: { "logging.diagnostic": true } }));
    assert.deepEqual(await readStoredSetting("logging.diagnostic", file), { found: true, value: true });
    await writeFile(file, "{ not json");
    assert.deepEqual(await readStoredSetting("logging.diagnostic", file), { found: false });
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
