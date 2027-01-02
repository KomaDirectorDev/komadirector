import assert from "node:assert/strict";
import { test } from "node:test";
import { countPlugins, missingPluginText, type PluginsView } from "../../src/plugins/model.ts";
import { type Job, canCancel, canRetry, countJobs, drawerOrder, formatSeconds, isUnsaved, jobDetail, jobTitle, keptUnsavedText, removeJobs, scopeJobs, upsert } from "../../src/jobs/model.ts";

function job(id: string, state: Job["state"], extra: Partial<Job> = {}): Job {
  return {
    id,
    pluginId: "generate.fake-blend",
    pluginVersion: "1.0.0",
    role: "generate",
    resource: "cpu",
    tag: "",
    state,
    cancelRequested: false,
    progress: 0,
    message: "",
    seed: 1,
    outputDir: `runs/${id}`,
    createdAt: "2026-12-06T00:00:00+00:00",
    startedAt: null,
    finishedAt: null,
    outputs: [],
    data: {},
    model: null,
    error: null,
    cachedFrom: null,
    retryOf: null,
    stage: "final",
    follows: null,
    settingsDiff: {},
    elapsedSec: null,
    opening: null,
    jobScope: null,
    cutId: null,
    saveError: null,
    ...extra,
  };
}

test("events add new jobs last and replace known ones", () => {
  let list = { jobs: [job("a", "queued")], paused: false };
  list = upsert(list, job("b", "queued"));
  list = upsert(list, job("a", "running", { progress: 0.5 }));
  assert.deepEqual(list.jobs.map((j) => [j.id, j.state, j.progress]), [["a", "running", 0.5], ["b", "queued", 0]]);
});

test("a late progress snapshot does not undo a finished job", () => {
  const list = { jobs: [job("a", "cancelled")], paused: false };
  assert.equal(upsert(list, job("a", "running", { progress: 0.9 })), list);
});

test("cleared jobs are removed", () => {
  const list = { jobs: [job("a", "succeeded"), job("b", "running")], paused: true };
  assert.deepEqual(removeJobs(list, ["a"]), { jobs: [list.jobs[1]], paused: true });
});

test("drawer order: running, queued, then finished newest first", () => {
  const jobs = [job("1", "succeeded"), job("2", "queued"), job("3", "failed"), job("4", "running"), job("5", "queued"), job("6", "cancelled")];
  assert.deepEqual(drawerOrder(jobs).map((j) => j.id), ["4", "2", "5", "6", "3", "1"]);
});

test("counts and actions", () => {
  const jobs = [job("1", "running"), job("2", "queued"), job("3", "failed"), job("4", "running", { cancelRequested: true })];
  assert.deepEqual(countJobs(jobs), { running: 2, queued: 1, failed: 1, unsaved: 0 });
  assert.deepEqual(jobs.map(canCancel), [true, true, false, false]);
  assert.deepEqual(jobs.map(canRetry), [false, false, true, false]);
  assert.equal(canRetry(job("x", "cancelled")), true);
});

test("titles and details", () => {
  assert.equal(jobTitle(job("a", "queued", { tag: "gap c002→c003" })), "generate · gap c002→c003");
  assert.equal(jobTitle(job("a", "queued")), "generate · generate.fake-blend");
  assert.equal(jobDetail(job("a", "running", { message: "candidate 1/4" })), "generate.fake-blend@1.0.0 · candidate 1/4");
  assert.equal(jobDetail(job("a", "running", { cancelRequested: true })), "generate.fake-blend@1.0.0 · cancelling…");
  assert.equal(jobDetail(job("a", "succeeded", { elapsedSec: 2.14 })), "generate.fake-blend@1.0.0 · 2.1 s");
  assert.equal(jobDetail(job("a", "succeeded", { cachedFrom: "z" })), "generate.fake-blend@1.0.0 · reused an earlier result");
  assert.equal(formatSeconds(75), "75 s");
  assert.equal(formatSeconds(185), "3 min 5 s");
});

test("plugin counts", () => {
  const plugin = (id: string, unavailableReason: string | null) => ({ id, unavailableReason }) as PluginsView["plugins"][number];
  const view = { contractVersion: "1", knownCapabilities: [], plugins: [plugin("a", null), plugin("b", "connection refused"), plugin("c", null)], problems: [{ source: "folder", origin: "x", error: "boom" }] } as PluginsView;
  assert.deepEqual(countPlugins(view), { ready: 2, offline: 1, broken: 1 });
});

test("only a list of plugins that is there says that none is installed", () => {
  const none = "No render plugin is installed.";
  assert.equal(missingPluginText({ data: undefined, error: null }, none), "Loading plugins…");
  assert.equal(missingPluginText({ data: undefined, error: new Error("refused") }, none), "The list of plugins could not be read.");
  assert.equal(missingPluginText({ data: { plugins: [] }, error: null }, none), none);
  // A later read that fails keeps the list that was read before.
  assert.equal(missingPluginText({ data: { plugins: [] }, error: new Error("refused") }, none), none);
});

test("only jobs of the open project opening are listed", () => {
  const list = { jobs: [job("old", "cancelled", { jobScope: "a" }), job("mine", "failed", { jobScope: "b" }), job("any", "succeeded")], paused: true };
  assert.deepEqual(
    scopeJobs(list, "b").jobs.map((j) => j.id),
    ["mine", "any"],
  );
  assert.equal(scopeJobs(list, "b").paused, true);
  assert.deepEqual(
    scopeJobs(list, null).jobs.map((j) => j.id),
    ["any"],
  );
  const own = { jobs: [job("mine", "failed", { jobScope: "b" })], paused: false };
  assert.equal(scopeJobs(own, "b"), own, "unchanged lists keep their identity");
});

test("Clear finished says how many jobs it kept, until their results are saved", () => {
  const lost = (id: string) => job(id, "succeeded", { saveError: "No space left on device" });
  const failed = job("f", "failed", { saveError: "No space left on device" }); // no results: not kept, not counted
  assert.equal(keptUnsavedText(0, [job("a", "succeeded")]), null);
  assert.equal(keptUnsavedText(1, [lost("a"), failed]), "Kept 1 finished job: its results are not saved. Save them again, then clear it.");
  assert.equal(keptUnsavedText(2, [lost("a"), lost("b")]), "Kept 2 finished jobs: their results are not saved. Save them again, then clear them.");
  assert.equal(keptUnsavedText(2, [lost("a"), job("b", "succeeded")])?.startsWith("Kept 1 finished job:"), true);
  assert.equal(keptUnsavedText(1, [job("a", "succeeded")]), null);
  assert.equal(keptUnsavedText(1, [lost("a"), lost("later")])?.startsWith("Kept 1 "), true); // a later job was not kept by it
});

test("a finished job whose results could not be saved counts as not saved", () => {
  const unsaved = job("u", "succeeded", { saveError: "the results could not be saved: No space left on device" });
  assert.equal(isUnsaved(unsaved), true);
  assert.equal(isUnsaved(job("s", "succeeded")), false);
  assert.equal(canRetry(unsaved), false); // saved again, never generated again
  assert.deepEqual(countJobs([unsaved, job("s", "succeeded")]), { running: 0, queued: 0, failed: 0, unsaved: 1 });
});
