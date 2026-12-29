// The stub that plays a shell whose secrets file is held.
import assert from "node:assert/strict";
import { test } from "node:test";
import { createShell } from "@komadirector/shell-contract";
import { createMockShell } from "../src/index.ts";

test("stubbed answers of secrets.status come in order, then the real ones", async () => {
  const { bridge, driver } = createMockShell();
  const shell = createShell(bridge);
  driver.stubSecretsStatus(Promise.reject(new Error("held")));
  driver.stubSecretsStatus(Promise.resolve(["GEMINI_API_KEY"]));
  await assert.rejects(shell.invoke("secrets.status"), { name: "ShellError", message: "held" });
  assert.equal((await shell.invoke("secrets.status")).secrets.GEMINI_API_KEY.set, true);
  assert.equal((await shell.invoke("secrets.status")).secrets.GEMINI_API_KEY.set, false);
});
