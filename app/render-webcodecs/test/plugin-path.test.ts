// The whole export path: a real core with the installed `render.webcodecs` plugin renders a
// built timeline through `POST /timeline/export`; the plugin starts this runtime (dist/main.cjs)
// in Electron, never shown. Needs the core's environment with the plugin installed (core/.venv or
// KOMADIRECTOR_CORE_PYTHON) and a built runtime. The clip test also needs the fake plugins
// (`motion.fake-crossfade` makes the clip).
import { CoreProcess, developmentCore } from "@komadirector/shell-electron/core";
import { ALL_FORMATS, FilePathSource, Input } from "mediabunny";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { PNG } from "pngjs";
import type { Rgb } from "./gif.ts";
import { buildProbe, near, probe } from "./probe/run.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
let dir: string;
let core: CoreProcess;
let base: string;
let token: string;

/**
 * The opening a change names (strict W: the core refuses a change that names none, 428): the one open now,
 * `none` when no project is open. A test that sets up its project through the API acts on whatever is open.
 */
async function openingNow(baseUrl: string, token: string): Promise<string> {
  const response = await fetch(`${baseUrl}/project`, { headers: { Authorization: `Bearer ${token}` } });
  const header = response.headers.get("X-Project-Opening");
  if (header) return header;
  if (!response.ok) return "none";
  return ((await response.json()) as { opening: string }).opening;
}

async function api<T>(method: string, url: string, body?: unknown): Promise<T> {
  const opening = method === "GET" ? {} : { "X-Project-Opening": await openingNow(base, token) };
  const response = await fetch(`${base}${url}`, {
    method,
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", ...opening },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  const text = await response.text();
  assert.ok(response.ok, `${method} ${url}: ${response.status} ${text}`);
  return JSON.parse(text) as T;
}

function png(file: string, width: number, height: number, rgb: [number, number, number]): string {
  const image = new PNG({ width, height });
  for (let i = 0; i < width * height; i++) {
    const x = i % width;
    const on = Math.floor(x / 10) % 2 === 0;
    image.data[i * 4] = on ? rgb[0] : 255;
    image.data[i * 4 + 1] = on ? rgb[1] : 255;
    image.data[i * 4 + 2] = on ? rgb[2] : 255;
    image.data[i * 4 + 3] = 255;
  }
  writeFileSync(file, PNG.sync.write(image));
  return file;
}

before(async () => {
  dir = mkdtempSync(path.join(tmpdir(), "komadirector-export-"));
  await buildProbe(dir);
  core = new CoreProcess({ ...developmentCore(coreDir), env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config") } });
  const status = await core.start();
  assert.equal(status.state, "ready", status.message ?? "");
  assert.ok(status.endpoint);
  base = status.endpoint.baseUrl;
  token = status.endpoint.token;
});

after(async () => {
  await core?.stop();
  rmSync(dir, { recursive: true, force: true, maxRetries: 5 });
});

interface Job {
  id: string;
  state: string;
  error: string | null;
  outputs: string[];
}

test("an image timeline exports as a video through the core and the render.webcodecs plugin", async () => {
  const health = await api<{ status: string; message: string }>("GET", "/plugins/render.webcodecs/health");
  assert.equal(health.status, "ok", health.message);

  const folder = path.join(dir, "project");
  await api("POST", "/project/create", { folder });
  const files = [png(path.join(dir, "wide.png"), 160, 80, [200, 30, 30]), png(path.join(dir, "tall.png"), 60, 150, [30, 30, 200])];
  await api("POST", "/cuts/import", { files });
  const built = await api<{ project: { timeline: { durationFrames: number }[]; settings: { width: number; height: number } } }>(
    "POST",
    "/timeline/build",
    { folder },
  );
  assert.deepEqual(built.project.settings, { width: 1080, height: 1920, fps: 30 });
  const frames = built.project.timeline.reduce((sum, item) => sum + item.durationFrames, 0);

  // A low-resolution export keeps the test fast; the default size is the project's 1080x1920.
  let job = await api<Job>("POST", "/timeline/export", { folder, pluginId: "render.webcodecs", width: 108, height: 192 });
  const deadline = Date.now() + 120_000;
  while (!["succeeded", "failed", "cancelled"].includes(job.state)) {
    assert.ok(Date.now() < deadline, "the export did not finish in time");
    await new Promise((resolve) => setTimeout(resolve, 100));
    job = await api<Job>("GET", `/jobs/${job.id}`);
  }
  assert.equal(job.state, "succeeded", job.error ?? "");
  assert.equal(job.outputs.length, 1);
  assert.match(job.outputs[0]!, /\/video\.mp4$/);

  const input = new Input({ source: new FilePathSource(path.join(folder, job.outputs[0]!)), formats: ALL_FORMATS });
  try {
    const track = await input.getPrimaryVideoTrack();
    assert.ok(track);
    assert.equal(track.codec, "avc");
    assert.equal(track.displayWidth, 108);
    assert.equal(track.displayHeight, 192);
    assert.equal((await track.computePacketStats()).packetCount, frames);
  } finally {
    input.dispose();
  }

  const record = await api<{ data: Record<string, unknown>; model: string; inputHashes: Record<string, string> }>(
    "GET",
    `/runs/${job.id}`,
  );
  assert.equal(record.data.encoder, "webcodecs");
  assert.equal(record.data.hardwareAcceleration, "prefer-software");
  assert.equal(record.data.frames, frames);
  assert.match(String(record.data.electronVersion), /^\d+\./);
  assert.match(String(record.data.mediabunnyVersion), /^\d+\./);
  assert.ok(Object.keys(record.inputHashes).some((rel) => rel.startsWith("cuts/")), "the cut images are recorded");
});

async function finished(job: Job): Promise<Job> {
  const deadline = Date.now() + 120_000;
  while (!["succeeded", "failed", "cancelled"].includes(job.state)) {
    assert.ok(Date.now() < deadline, "the job did not finish in time");
    await new Promise((resolve) => setTimeout(resolve, 100));
    job = await api<Job>("GET", `/jobs/${job.id}`);
  }
  assert.equal(job.state, "succeeded", job.error ?? "");
  return job;
}

function solidPng(file: string, size: number, rgb: Rgb): string {
  const image = new PNG({ width: size, height: size });
  for (let i = 0; i < size * size; i++) image.data.set([...rgb, 255], i * 4);
  writeFileSync(file, PNG.sync.write(image));
  return file;
}

interface Item {
  kind: string;
  durationFrames: number;
  ref: string;
}

test("a gap filled with a clip exports as a video that plays the clip", async () => {
  const folder = path.join(dir, "clip-project");
  await api("POST", "/project/create", { folder });
  const red: Rgb = [220, 30, 30];
  const blue: Rgb = [30, 30, 220];
  await api("POST", "/cuts/import", { files: [solidPng(path.join(dir, "red.png"), 64, red), solidPng(path.join(dir, "blue.png"), 64, blue)] });

  // The fake motion plugin crossfades red into blue: a 9-frame GIF at 10 fps, attached to the gap.
  const motion = await finished(
    await api<Job>("POST", "/jobs", {
      pluginId: "motion.fake-crossfade",
      input: { cut_a: "cuts/c001.png", cut_b: "cuts/c002.png", duration_frames: 9, fps: 10 },
      settings: {},
      gap: ["c001", "c002"],
    }),
  );
  const clip = motion.outputs[0]!;
  assert.match(clip, /\.gif$/);
  await api("PUT", "/gaps/c001/c002/clip", { path: clip });
  const built = await api<{ project: { timeline: Item[] } }>("POST", "/timeline/build", { folder });
  const timeline = built.project.timeline;
  assert.deepEqual(timeline.map((item) => item.kind), ["image", "clip", "image"]);
  assert.equal(timeline[1]!.ref, clip);
  const frames = timeline.reduce((sum, item) => sum + item.durationFrames, 0);

  const job = await finished(await api<Job>("POST", "/timeline/export", { folder, pluginId: "render.webcodecs", width: 108, height: 192 }));
  const video = path.join(folder, job.outputs[0]!);
  const { width, height, frames: decoded } = await probe(dir, video, 1, 6);
  assert.deepEqual([width, height, decoded.length], [108, 192, frames]);

  // Rows of 32 px: row 2 is inside the 108x108 square (y 42 to 150) every item is contained in, row 0 above it.
  const middle = decoded.map((cells) => cells[2]!);
  const start = timeline[0]!.durationFrames;
  const length = timeline[1]!.durationFrames;
  assert.equal(length, 27, "9 frames at 10 fps last 27 frames at the project's 30 fps");
  assert.ok(near(middle[start - 1], red), `the first cut: ${JSON.stringify(middle[start - 1])}`);
  assert.ok(near(middle[start], red), `the clip's first frame is cut A: ${JSON.stringify(middle[start])}`);
  // Stretch: frame 13 of 27 shows clip frame 4 of 9, the half-way blend no still image has.
  const half: Rgb = [125, 30, 125];
  assert.ok(near(middle[start + 13], half), `the clip's middle frame: ${JSON.stringify(middle[start + 13])}`);
  assert.ok(near(middle[start + length - 1], blue), `the clip's last frame is cut B: ${JSON.stringify(middle[start + length - 1])}`);
  assert.ok(near(middle.at(-1), blue), "the second cut");
  // Letterbox above the square.
  assert.ok(near(decoded[start + 13]![0], [0, 0, 0], 60), `letterbox: ${JSON.stringify(decoded[start + 13]![0])}`);

  const record = await api<{ data: Record<string, unknown>; inputHashes: Record<string, string> }>("GET", `/runs/${job.id}`);
  assert.equal(record.data.frames, frames);
  assert.ok(Object.keys(record.inputHashes).includes(clip), "the clip is recorded as an input");
});
