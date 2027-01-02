import assert from "node:assert/strict";
import { describe, test } from "node:test";
import type { Job } from "../../src/jobs/model.ts";
import {
  type PreprocessStep,
  addStep,
  cutPreprocessJobs,
  isCutPreprocessRunning,
  latestCutPreprocessError,
  moveStep,
  removeStep,
  stepStatus,
  toggleStep,
  saveStepSettings,
  updateStepSettings,
} from "../../src/workspaces/arrange/preprocess.ts";

const makeStep = (overrides: Partial<PreprocessStep> = {}): PreprocessStep => ({
  id: "s001",
  pluginId: "preprocess.fake-tone",
  settings: {},
  enabled: true,
  output: null,
  runId: null,
  ...overrides,
});

const makeJob = (overrides: Partial<Job> = {}): Job => ({
  id: "j1",
  pluginId: "preprocess.fake-tone",
  pluginVersion: "1",
  role: "preprocess",
  resource: "cpu",
  tag: "preprocess c001 (1/1)",
  state: "running",
  cancelRequested: false,
  progress: 0.5,
  message: "",
  seed: 0,
  outputDir: "runs/j1",
  createdAt: "2026-12-08T00:00:00Z",
  startedAt: "2026-12-08T00:00:00Z",
  finishedAt: null,
  elapsedSec: null,
  opening: null,
  jobScope: null,
  cutId: "c001",
  saveError: null,
  outputs: [],
  data: {},
  model: null,
  error: null,
  cachedFrom: null,
  retryOf: null,
  stage: "final",
  follows: null,
  settingsDiff: {},
  ...overrides,
});

describe("arrange preprocess helpers", () => {
  test("addStep appends an enabled step with null id and copied default settings", () => {
    const existing = [makeStep({ id: "s001", pluginId: "preprocess.a", settings: { k: 1 } })];
    const next = addStep(existing, "preprocess.b", { radius: 5 });
    assert.equal(next.length, 2);
    assert.equal(next[0]!.id, "s001");
    assert.equal(next[1]!.id, null);
    assert.equal(next[1]!.pluginId, "preprocess.b");
    assert.deepEqual(next[1]!.settings, { radius: 5 });
    assert.equal(next[1]!.enabled, true);
  });

  test("removeStep drops only the chosen index", () => {
    const steps = [makeStep({ id: "s1" }), makeStep({ id: "s2" }), makeStep({ id: "s3" })];
    const next = removeStep(steps, 1);
    assert.deepEqual(
      next.map((s) => s.id),
      ["s1", "s3"],
    );
  });

  test("moveStep reorders steps and ignores out-of-range moves", () => {
    const steps = [makeStep({ id: "s1" }), makeStep({ id: "s2" }), makeStep({ id: "s3" })];
    assert.deepEqual(
      moveStep(steps, 0, 2).map((s) => s.id),
      ["s2", "s3", "s1"],
    );
    assert.deepEqual(
      moveStep(steps, 2, 1).map((s) => s.id),
      ["s1", "s3", "s2"],
    );
    assert.deepEqual(
      moveStep(steps, -1, 1).map((s) => s.id),
      ["s1", "s2", "s3"],
    );
  });

  test("toggleStep and updateStepSettings update only the target step", () => {
    const steps = [makeStep({ id: "s1", enabled: true }), makeStep({ id: "s2", enabled: true })];
    const toggled = toggleStep(steps, 0, false);
    assert.equal(toggled[0]!.enabled, false);
    assert.equal(toggled[1]!.enabled, true);

    const updated = updateStepSettings(steps, 1, { threshold: 200 });
    assert.deepEqual(updated[0]!.settings, {});
    assert.deepEqual(updated[1]!.settings, { threshold: 200 });
  });

  test("saveStepSettings marks only the step the user saved, and no other change marks one", () => {
    const steps = [makeStep({ id: "s1", settings: { key_env: "A" } }), makeStep({ id: "s2" })];
    assert.deepEqual(
      saveStepSettings(steps, 1, { key_env: "B" }).map((s) => [s.id, s.settings, s.settingsSaved]),
      [["s1", { key_env: "A" }, undefined], ["s2", { key_env: "B" }, true]],
    );
    const others = [
      updateStepSettings(steps, 0, { key_env: "B" }), toggleStep(steps, 0, false), moveStep(steps, 0, 1), moveStep(steps, 0, 9),
      removeStep(steps, 1), addStep(steps, "preprocess.b"),
    ];
    assert.deepEqual(others.flat().filter((s) => "settingsSaved" in s), []);
  });

  test("cutPreprocessJobs, isCutPreprocessRunning, and stepStatus reflect live jobs", () => {
    const running = makeJob({ id: "j1", cutId: "c001", tag: "preprocess c001 (1/2)", state: "running", progress: 0.4 });
    const otherCut = makeJob({ id: "j2", cutId: "c002", tag: "preprocess c002 (1/1)", state: "running" });
    const failed = makeJob({ id: "j3", cutId: "c001", tag: "preprocess c001 (2/2)", pluginId: "preprocess.b", state: "failed" });

    assert.deepEqual(
      cutPreprocessJobs([running, otherCut, failed], "c001").map((j) => j.id),
      ["j1", "j3"],
    );
    assert.equal(isCutPreprocessRunning([running, otherCut], "c001"), true);
    assert.equal(isCutPreprocessRunning([otherCut], "c001"), false);

    assert.deepEqual(stepStatus(makeStep({ enabled: false }), [running], "c001"), { label: "off", tone: "idle" });
    assert.deepEqual(stepStatus(makeStep({ output: null }), [running], "c001"), { label: "40%", tone: "run" });
    assert.deepEqual(stepStatus(makeStep({ output: "derived/c001.png" }), [], "c001"), { label: "done", tone: "ok" });
    assert.deepEqual(
      stepStatus(makeStep({ pluginId: "preprocess.b", output: null }), [failed], "c001"),
      { label: "failed", tone: "bad" },
    );
    assert.deepEqual(stepStatus(makeStep({ output: null }), [], "c001"), { label: "pending", tone: "idle" });

    assert.equal(
      latestCutPreprocessError([running, makeJob({ id: "j4", state: "failed", error: "boom on step 2" })], "c001"),
      "boom on step 2",
    );
    assert.equal(
      latestCutPreprocessError([failed, makeJob({ id: "j5", state: "succeeded" })], "c001"),
      null,
    );

    // Structured cutId is authoritative: matches even with another tag, and ignores a tag-only or other-cut job.
    const byCutId = makeJob({ id: "j6", cutId: "c001", tag: "custom label", state: "queued" });
    const otherCutId = makeJob({ id: "j7", cutId: "c009", tag: "preprocess c001 (1/1)", state: "running" });
    const tagOnly = makeJob({ id: "j8", cutId: null, tag: "preprocess c001 (1/1)", state: "running" });
    assert.deepEqual(
      cutPreprocessJobs([byCutId, otherCutId, tagOnly], "c001").map((j) => j.id),
      ["j6"],
    );
    assert.equal(isCutPreprocessRunning([byCutId], "c001"), true);
    assert.equal(isCutPreprocessRunning([otherCutId, tagOnly], "c001"), false);
  });
});
