import assert from "node:assert/strict";
import test from "node:test";
import {
  type ExportJobLike,
  type ExportRunLike,
  defaultRenderPlugin,
  lastDestination,
  moveRememberedDestination,
  outputPath,
  parentFolder,
  rememberDestination,
  resolveExportEntry,
  sizeLabel,
  sizeOptions,
  suggestedVideoName,
} from "../../src/workspaces/timeline/export.ts";

test("render.webcodecs is the default when it is ready", () => {
  const plugin = (id: string, role = "render", unavailableReason: string | null = null) => ({ id, role, unavailableReason });
  assert.equal(defaultRenderPlugin([plugin("render.fake-gif"), plugin("render.webcodecs")])?.id, "render.webcodecs");
  assert.equal(defaultRenderPlugin([plugin("render.webcodecs", "render", "not built"), plugin("render.fake-gif")])?.id, "render.fake-gif");
  assert.equal(defaultRenderPlugin([plugin("render.webcodecs", "render", "not built")])?.id, "render.webcodecs");
  assert.equal(defaultRenderPlugin([plugin("generate.x", "generate")]), undefined);
});

test("sizes: the project's, half and quarter, even and without duplicates", () => {
  assert.deepEqual(sizeOptions({ width: 1080, height: 1920 }).map(sizeLabel), ["1080×1920", "540×960", "270×480"]);
  assert.deepEqual(sizeOptions({ width: 90, height: 160 }).map(sizeLabel), ["90×160", "44×80", "22×40"]);
  assert.deepEqual(sizeOptions({ width: 3, height: 3 }).map(sizeLabel), ["2×2"]);
});

test("output paths follow the project folder's separator", () => {
  assert.equal(outputPath(String.raw`C:\work\p`, "runs/abc/video.mp4"), String.raw`C:\work\p\runs\abc\video.mp4`);
  assert.equal(outputPath("/home/a/p/", "runs/abc/video.mp4"), "/home/a/p/runs/abc/video.mp4");
});

test("the save dialog suggests a name with the finished render's extension", () => {
  assert.equal(suggestedVideoName(String.raw`C:\work\ep01`, false, "runs/x/video.webm", null), "ep01.webm");
  assert.equal(suggestedVideoName("/home/a/ep01/", false, "runs/x/video.gif", "/home/a/final.mp4"), "final.gif");
  assert.equal(suggestedVideoName(String.raw`C:\AppData\untitled-1`, true, "runs/x/video.gif", null), "video.gif");
});

test("the folder of a saved video", () => {
  assert.equal(parentFolder(String.raw`C:\Videos\ep01.mp4`), String.raw`C:\Videos`);
  assert.equal(parentFolder(String.raw`C:\ep01.mp4`), "C:\\");
  assert.equal(parentFolder("/home/a/ep01.mp4"), "/home/a");
  assert.equal(parentFolder("/ep01.mp4"), "/");
});

const job = (overrides: Partial<ExportJobLike> & Pick<ExportJobLike, "id" | "state">): ExportJobLike => ({
  pluginId: "render.fake-gif",
  pluginVersion: "1.0.0",
  progress: overrides.state === "succeeded" ? 1 : 0,
  message: "",
  cancelRequested: false,
  error: null,
  outputs: overrides.state === "succeeded" ? [`runs/${overrides.id}/video.gif`] : [],
  cachedFrom: null,
  elapsedSec: overrides.state === "succeeded" ? 1.2 : null,
  retryOf: null,
  ...overrides,
});

const run = (overrides: Partial<ExportRunLike> & Pick<ExportRunLike, "id" | "state">): ExportRunLike => ({
  pluginId: "render.fake-gif",
  pluginVersion: "1.0.0",
  role: "render",
  error: null,
  outputs: overrides.state === "succeeded" ? [`runs/${overrides.id}/video.gif`] : [],
  cachedFrom: null,
  elapsedSec: overrides.state === "succeeded" ? 1.2 : null,
  ...overrides,
});

test("resolveExportEntry follows retries and falls back to succeeded render runs", () => {
  const first = job({ id: "j1", state: "cancelled" });
  const retried = job({ id: "j2", state: "running", progress: 0.4, retryOf: "j1" });
  assert.equal(resolveExportEntry([first, retried], [], "j1")?.id, "j2");

  // Once cleared from the in-memory job list, the matching run record stays available.
  const r1 = run({ id: "r1", state: "succeeded" });
  const r2 = run({ id: "r2", state: "succeeded" });
  assert.equal(resolveExportEntry([], [r1, r2], "r1")?.id, "r1");

  // After a restart or reopen (no exportJobId), the newest succeeded render run is shown.
  const failed = run({ id: "r3", state: "failed", error: "boom" });
  const nonRender = run({ id: "r4", role: "generate", state: "succeeded" });
  assert.equal(resolveExportEntry([], [r1, r2, failed, nonRender], null)?.id, "r2");
  assert.equal(resolveExportEntry([], [failed, nonRender], null), null);
});

test("moveRememberedDestination carries the saved path across Save as", () => {
  rememberDestination("/tmp/untitled-1", "/videos/ep01.gif");
  moveRememberedDestination("/tmp/untitled-1", "/work/ep01");
  assert.equal(lastDestination("/tmp/untitled-1"), null);
  assert.equal(lastDestination("/work/ep01"), "/videos/ep01.gif");
});
