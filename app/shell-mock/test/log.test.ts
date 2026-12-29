// The mock shell's log: lines stay in memory for tests, the newest 1000 of them.
import assert from "node:assert/strict";
import { test } from "node:test";
import { MOCK_LOG_FOLDER, createMockShell } from "../src/index.ts";

test("log.write keeps the newest 1000 lines; log.mode is off; log.openFolder records the mock folder", async () => {
  const { bridge, driver } = createMockShell();
  for (let i = 0; i < 1005; i++) {
    const result = await bridge.invoke("log.write", { level: "info", event: "project.command-failed", error: "TypeError", message: `line ${i}` });
    assert.ok(result.ok);
  }
  assert.equal(driver.logLines.length, 1000);
  assert.equal(driver.logLines[0], "INFO project.command-failed (TypeError): line 5");
  assert.equal(driver.logLines.at(-1), "INFO project.command-failed (TypeError): line 1004");
  assert.deepEqual(await bridge.invoke("log.mode", null), { ok: true, value: { diagnostic: false } });
  assert.ok((await bridge.invoke("log.openFolder", null)).ok);
  assert.deepEqual(driver.opened, [MOCK_LOG_FOLDER]);
});
