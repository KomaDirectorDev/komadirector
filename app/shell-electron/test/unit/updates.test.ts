import assert from "node:assert/strict";
import test from "node:test";
import { ShellError, type UpdateStatus } from "@komadirector/shell-contract";
import { Updates } from "../../src/updates.ts";

test("checks and downloads separately, then installs only on explicit apply", async () => {
  const states: UpdateStatus["state"][] = [];
  const calls: string[] = [];
  let finishDownload!: () => void;
  const pending = new Promise<void>((resolve) => { finishDownload = resolve; });
  const updates = new Updates({
    check: async () => { calls.push("check"); return "0.2.0"; },
    download: () => { calls.push("download"); return pending; },
  }, (status) => states.push(status.state), async () => { calls.push("install"); });

  await assert.rejects(updates.apply(), { name: "ShellError", type: "NotSupported" });
  assert.deepEqual(await updates.check(), { state: "available", version: "0.2.0", message: null });
  assert.deepEqual(calls, ["check"]);
  const downloading = updates.download();
  assert.equal((await updates.check()).state, "downloading");
  assert.equal((await updates.download()).state, "downloading");
  finishDownload();
  assert.equal((await downloading).state, "downloaded");
  await assert.rejects(updates.apply(true), /Save or discard project changes/);
  assert.equal(updates.status.state, "downloaded");
  await updates.apply();
  assert.deepEqual(calls, ["check", "download", "install"]);
  assert.deepEqual(states, ["checking", "available", "downloading", "downloaded", "installing"]);
});

test("rechecks after network failure and keeps a download ready if the restart is blocked", async () => {
  let attempts = 0;
  const updates = new Updates({
    check: async () => {
      if (++attempts === 1) throw new Error("offline");
      return "0.2.0";
    },
    download: async () => {},
  }, () => {}, async () => { throw new ShellError("Failed", "Finish running jobs before restarting."); });

  assert.equal((await updates.check()).state, "failed");
  assert.equal((await updates.check()).state, "available");
  await updates.download();
  await assert.rejects(updates.apply(), /Finish running jobs/);
  assert.equal(updates.status.state, "downloaded");
});
