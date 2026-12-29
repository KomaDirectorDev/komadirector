// Runs the built render runtime (dist/main.cjs) in Electron on small timelines. The window is
// never shown and never focusable (src/main.ts), so nothing appears on screen. Clip timelines (v2,
//) are checked frame by frame with a decoding probe (test/probe/), also in a hidden window.
import { ALL_FORMATS, FilePathSource, Input } from "mediabunny";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { after, before, test } from "node:test";
import { PNG } from "pngjs";
import { guardDialogs } from "../../test/native-dialogs.ts";
import type { RenderEvent, RenderRequest } from "../src/protocol.ts";
import { type Rgb, writeGif } from "./gif.ts";
import { buildProbe, near, probe as probeVideo } from "./probe/run.ts";

const root = path.resolve(import.meta.dirname, "..");
const entry = path.join(root, "dist", "main.cjs");
const electron = createRequire(import.meta.url)("electron") as unknown as string;
let dir: string;

/** A test card: coloured stripes and a dark block, so motion and fades change the pixels. */
function card(file: string, width: number, height: number, hue: [number, number, number]): string {
  const png = new PNG({ width, height });
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const i = (y * width + x) * 4;
      const stripe = Math.floor(x / 12) % 2 === 0;
      const block = x > width / 3 && x < (2 * width) / 3 && y > height / 3 && y < (2 * height) / 3;
      png.data[i] = block ? 20 : stripe ? hue[0] : 255;
      png.data[i + 1] = block ? 20 : stripe ? hue[1] : 255;
      png.data[i + 2] = block ? 20 : stripe ? hue[2] : 255;
      png.data[i + 3] = 255;
    }
  }
  writeFileSync(file, PNG.sync.write(png));
  return file;
}

function timeline(name: string, items: { image: string; duration_frames: number; motion: string; transition: string; focus?: [number, number] }[]): string {
  const file = path.join(dir, `${name}.json`);
  writeFileSync(file, JSON.stringify({ items }));
  return file;
}

/** A render timeline v2 file (`RenderTimelineV2`), written as the core writes it. */
function timelineV2(name: string, items: Record<string, unknown>[]): string {
  const file = path.join(dir, `${name}.json`);
  writeFileSync(file, JSON.stringify({ version: 2, items }));
  return file;
}

function solid(file: string, width: number, height: number, rgb: Rgb): string {
  const png = new PNG({ width, height });
  for (let i = 0; i < width * height; i++) png.data.set([...rgb, 255], i * 4);
  writeFileSync(file, PNG.sync.write(png));
  return file;
}

function request(name: string, overrides: Partial<RenderRequest> & { timeline: string }): string {
  const req: RenderRequest = {
    version: 1,
    output: path.join(dir, `${name}.mp4`),
    width: 90,
    height: 160,
    fps: 10,
    codec: "avc",
    hardwareAcceleration: "prefer-software",
    bitrate: 400_000,
    keyFrameIntervalSec: 2,
    ...overrides,
  };
  const file = path.join(dir, `${name}.request.json`);
  writeFileSync(file, JSON.stringify(req));
  return file;
}

/** The runtime is an Electron app: never start it as plain Node. */
function withoutRunAsNode(): NodeJS.ProcessEnv {
  const env = { ...process.env };
  delete env.ELECTRON_RUN_AS_NODE;
  return env;
}

interface Run {
  code: number | null;
  events: RenderEvent[];
  stderr: string;
}

function run(requestFile: string, onEvent?: (event: RenderEvent) => void, extra: string[] = []): Promise<Run> {
  return start(["--request", requestFile, ...extra], onEvent);
}

async function start(args: string[], onEvent?: (event: RenderEvent) => void): Promise<Run> {
  const dialogs = await guardDialogs("render");
  const child = spawn(electron, [...(process.platform === "linux" ? ["--no-sandbox"] : []), ...dialogs.args, entry, ...args], {
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
    env: { ...withoutRunAsNode(), ...dialogs.env },
  });
  dialogs.watch(child);
  const events: RenderEvent[] = [];
  let stderr = "";
  child.stderr.on("data", (chunk: Buffer) => (stderr += chunk.toString()));
  createInterface({ input: child.stdout }).on("line", (line) => {
    if (!line.trim()) return;
    const event = JSON.parse(line) as RenderEvent;
    events.push(event);
    onEvent?.(event);
  });
  return new Promise((resolve) => child.on("close", (code) => resolve({ code, events, stderr })));
}

function last(result: Run): RenderEvent {
  const event = result.events.at(-1);
  assert.ok(event, `no events; stderr: ${result.stderr}`);
  return event;
}

const probe = (video: string, columns: number, rows: number) => probeVideo(dir, video, columns, rows);

function assertColours(frames: Rgb[][], cell: number, expected: Rgb[], label: string): void {
  const actual = frames.map((cells) => cells[cell]);
  assert.equal(actual.length, expected.length, label);
  expected.forEach((rgb, i) => assert.ok(near(actual[i], rgb), `${label}: frame ${i} is ${JSON.stringify(actual[i])}, expected about ${JSON.stringify(rgb)}`));
}

const RED: Rgb = [220, 30, 30];
const GREEN: Rgb = [30, 200, 30];
const BLUE: Rgb = [30, 30, 220];
const YELLOW: Rgb = [230, 220, 30];
const GREY: Rgb = [128, 128, 128];
const MAGENTA: Rgb = [210, 40, 210];
const BLACK: Rgb = [0, 0, 0];

let images: string[];
before(async () => {
  assert.ok(existsSync(entry), "build the runtime first (npm run build)");
  dir = mkdtempSync(path.join(tmpdir(), "komadirector-render-test-"));
  await buildProbe(dir);
  images = [
    card(path.join(dir, "wide.png"), 240, 120, [200, 40, 40]),
    card(path.join(dir, "square.png"), 160, 160, [40, 160, 40]),
    card(path.join(dir, "tall.png"), 100, 260, [40, 40, 200]),
  ];
});

after(() => rmSync(dir, { recursive: true, force: true, maxRetries: 5 }));

const sha256 = (file: string) => createHash("sha256").update(readFileSync(file)).digest("hex");

test("renders a valid H.264 MP4 of the right size and frame count, tagged BT.709 limited", async () => {
  const items = [
    { image: images[0]!, duration_frames: 12, motion: "pan_rtl", transition: "cut" },
    { image: images[1]!, duration_frames: 9, motion: "zoom_in", transition: "fade" },
    { image: images[2]!, duration_frames: 7, motion: "tilt_down", transition: "fade" },
  ];
  const result = await run(request("avc", { timeline: timeline("avc", items) }));
  const done = last(result);
  assert.equal(result.code, 0, result.stderr);
  assert.equal(done.event, "done");
  assert.ok(done.event === "done");
  assert.equal(done.frames, 28);
  assert.match(done.codec, /^avc1\./);
  assert.equal(done.container, "mp4");
  assert.equal(done.hardwareAcceleration, "prefer-software");
  assert.match(done.mediabunnyVersion, /^\d+\.\d+\.\d+$/);
  assert.ok(result.events.some((e) => e.event === "progress"));

  const input = new Input({ source: new FilePathSource(done.output), formats: ALL_FORMATS });
  try {
    assert.equal((await input.getFormat()).name, "MP4");
    const track = await input.getPrimaryVideoTrack();
    assert.ok(track);
    assert.equal(track.codec, "avc");
    assert.equal(track.displayWidth, 90);
    assert.equal(track.displayHeight, 160);
    const stats = await track.computePacketStats();
    assert.equal(stats.packetCount, 28);
    assert.ok(Math.abs(stats.averagePacketRate - 10) < 1e-6);
    assert.equal(await track.computeDuration(), 2.8);
    assert.deepEqual(await track.getColorSpace(), { primaries: "bt709", transfer: "bt709", matrix: "bt709", fullRange: false });
    assert.equal(await input.getMetadataTags().then((tags) => tags.creationTime), undefined);
  } finally {
    input.dispose();
  }
  assert.deepEqual(readdirSync(dir).filter((f) => f.endsWith(".part")), []);
});

test("still-image focus changes the zoomed frame in both timeline formats", async () => {
  const png = new PNG({ width: 90, height: 160 });
  for (let p = 0; p < png.width * png.height; p++) {
    png.data.set([...(p % png.width < png.width / 2 ? RED : BLUE), 255], p * 4);
  }
  const image = path.join(dir, "focus-card.png");
  writeFileSync(image, PNG.sync.write(png));
  const still = { image, duration_frames: 3, motion: "zoom_in", transition: "cut" };
  const items = [
    { ...still, focus: [0.1, 0.2] as [number, number] },
    { ...still, focus: [0.9, 0.8] as [number, number] },
  ];
  const files = [timeline("focus-v1", items), timelineV2("focus-v2", items.map((item) => ({ type: "image", ...item })))];
  for (const [i, file] of files.entries()) {
    const result = await run(request(`focus-${i}`, { timeline: file }));
    const done = last(result);
    assert.equal(result.code, 0, result.stderr);
    assert.ok(done.event === "done");
    const { frames } = await probe(done.output, 15, 1);
    assertColours([frames[2]!, frames[5]!], 7, [RED, BLUE], `v${i + 1} zoomed centre`);
  }
});

test("software H.264: the same input gives the same bytes on this machine", async () => {
  const items = [
    { image: images[1]!, duration_frames: 6, motion: "zoom_in", transition: "cut" },
    { image: images[0]!, duration_frames: 6, motion: "pan_rtl", transition: "fade" },
  ];
  const file = timeline("same", items);
  const [a, b] = await Promise.all([
    run(request("same-a", { timeline: file })),
    run(request("same-b", { timeline: file })),
  ]);
  assert.equal(a.code, 0, a.stderr);
  assert.equal(b.code, 0, b.stderr);
  assert.equal(sha256(path.join(dir, "same-a.mp4")), sha256(path.join(dir, "same-b.mp4")));
});

test("VP9 in WebM", async () => {
  const items = [{ image: images[2]!, duration_frames: 5, motion: "static", transition: "cut" }];
  const output = path.join(dir, "vp9.webm");
  const result = await run(request("vp9", { timeline: timeline("vp9", items), codec: "vp9", output }));
  const done = last(result);
  assert.equal(result.code, 0, result.stderr);
  assert.ok(done.event === "done");
  assert.equal(done.container, "webm");
  assert.match(done.codec, /^vp09\./);
  const input = new Input({ source: new FilePathSource(output), formats: ALL_FORMATS });
  try {
    assert.equal((await input.getFormat()).name, "WebM");
    const track = await input.getPrimaryVideoTrack();
    assert.ok(track);
    assert.equal((await track.computePacketStats()).packetCount, 5);
  } finally {
    input.dispose();
  }
});

test("the cancel file stops the render and removes the partial file", async () => {
  const items = [{ image: images[0]!, duration_frames: 3000, motion: "pan_rtl", transition: "cut" }];
  const output = path.join(dir, "cancel.mp4");
  const cancelFile = path.join(dir, "cancel.flag");
  const result = await run(request("cancel", { timeline: timeline("cancel", items), output, cancelFile }), (event) => {
    if (event.event === "progress" && event.frame < 3000) writeFileSync(cancelFile, "");
  });
  assert.equal(result.code, 2, result.stderr);
  assert.deepEqual(last(result), { event: "cancelled" });
  assert.equal(existsSync(output), false);
  assert.equal(existsSync(`${output}.part`), false);
});

test("--parent-pid: the render stops and removes the partial file once the parent is gone", async () => {
  // A stand-in for the plugin's process: alive until the render has started, then killed.
  const parent = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore", windowsHide: true });
  const parentPid = parent.pid;
  assert.ok(parentPid);
  const parentGone = new Promise((resolve) => parent.once("exit", resolve));
  const items = [{ image: images[0]!, duration_frames: 3000, motion: "pan_rtl", transition: "cut" }];
  const output = path.join(dir, "orphan.mp4");
  let killed = false;
  const result = await run(
    request("orphan", { timeline: timeline("orphan", items), output }),
    (event) => {
      if (event.event === "progress" && !killed) {
        killed = true;
        parent.kill("SIGKILL");
      }
    },
    ["--parent-pid", String(parentPid)],
  );
  await parentGone;
  assert.equal(result.code, 1, result.stderr);
  assert.deepEqual(last(result), { event: "error", message: `the parent process ${parentPid} exited` });
  assert.match(result.stderr, /the parent process \d+ exited/);
  assert.equal(existsSync(output), false);
  assert.equal(existsSync(`${output}.part`), false);
});

test("a missing image fails with a message and leaves no file", async () => {
  const items = [{ image: path.join(dir, "missing.png"), duration_frames: 3, motion: "static", transition: "cut" }];
  const output = path.join(dir, "missing.mp4");
  const result = await run(request("missing", { timeline: timeline("missing", items), output }));
  const event = last(result);
  assert.equal(result.code, 1);
  assert.ok(event.event === "error");
  assert.match(event.message, /cannot read timeline image 1/);
  assert.equal(existsSync(output), false);
});

test("a bad request fails before Electron starts a window", async () => {
  const file = path.join(dir, "odd.request.json");
  writeFileSync(file, JSON.stringify({ version: 1, timeline: "x", output: "y", width: 91, height: 160 }));
  const result = await run(file);
  assert.equal(result.code, 1);
  const event = last(result);
  assert.ok(event.event === "error");
  assert.match(event.message, /must be a positive number|must be even/);
});

test("--probe reports the versions and that H.264 encodes in software", async () => {
  const result = await start(["--probe"]);
  const probe = last(result);
  assert.equal(result.code, 0, result.stderr);
  assert.ok(probe.event === "probe", JSON.stringify(probe));
  assert.equal(probe.encoders.avc, true);
  assert.equal(typeof probe.encoders.vp9, "boolean");
  assert.match(probe.electronVersion, /^\d+\./);
  assert.match(probe.mediabunnyVersion, /^\d+\.\d+\.\d+$/);
  assert.equal(result.events.length, 1);
});

test("--profile puts the Chromium profile in the given folder and leaves it to the caller", async () => {
  const profile = path.join(dir, "profile");
  const items = [{ image: images[0]!, duration_frames: 2, motion: "static", transition: "cut" }];
  const result = await run(request("profile", { timeline: timeline("profile", items) }), undefined, ["--profile", profile]);
  assert.equal(result.code, 0, result.stderr);
  assert.equal(last(result).event, "done");
  assert.ok(readdirSync(profile).length > 0, "the runtime wrote its profile there");
});

// ------------------------------------------------------------------ render timeline v2: clips

/** A clip of solid frames, one colour each. */
function gif(name: string, width: number, height: number, colours: Rgb[]): string {
  return writeGif(path.join(dir, `${name}.gif`), width, height, colours.map((rgb) => Array.from({ length: width * height }, () => rgb)));
}

function clipEntry(file: string, extra: Record<string, unknown>): Record<string, unknown> {
  return { type: "clip", clip: file, transition: "cut", fit: "contain", retime: "stretch", width: 32, height: 16, ...extra };
}

test("a GIF clip between two images: retimed by stretch and contained in the frame", async () => {
  const clip = gif("stretch", 32, 16, [RED, GREEN, BLUE, YELLOW]);
  const file = timelineV2("gif", [
    { type: "image", image: solid(path.join(dir, "grey.png"), 90, 160, GREY), duration_frames: 3, motion: "static", transition: "cut" },
    clipEntry(clip, { duration_frames: 8, frames: 4, fps: 10 }),
    { type: "image", image: solid(path.join(dir, "magenta.png"), 90, 160, MAGENTA), duration_frames: 2, motion: "static", transition: "cut" },
  ]);
  const result = await run(request("gif", { timeline: file }));
  const done = last(result);
  assert.equal(result.code, 0, result.stderr + JSON.stringify(done));
  assert.ok(done.event === "done");
  assert.equal(done.frames, 13);
  // 1 column, 8 rows of 20 px: the 90x45 clip covers rows 3 and 4 (y 57.5 to 102.5); row 0 is letterbox.
  const { width, height, frames } = await probe(done.output, 1, 8);
  assert.deepEqual([width, height, frames.length], [90, 160, 13]);
  const clipFrames = [RED, RED, GREEN, GREEN, BLUE, BLUE, YELLOW, YELLOW];
  assertColours(frames, 3, [GREY, GREY, GREY, ...clipFrames, MAGENTA, MAGENTA], "clip centre");
  assertColours(frames, 0, [GREY, GREY, GREY, ...clipFrames.map(() => BLACK), MAGENTA, MAGENTA], "letterbox");
});

test("MP4 and WebM clips: hold at the clip's fps, cover a region over a backdrop, fade in", async () => {
  // The clips are rendered by the runtime itself: red, green, blue, two frames each, at 10 fps.
  const colours = [RED, GREEN, BLUE].map((rgb, i) => solid(path.join(dir, `c${i}.png`), 64, 32, rgb));
  const source = timeline("clip-source", colours.map((image) => ({ image, duration_frames: 2, motion: "static", transition: "cut" })));
  const clips: string[] = [];
  for (const [codec, suffix] of [["avc", "mp4"], ["vp9", "webm"]] as const) {
    const output = path.join(dir, `source.${suffix}`);
    const made = await run(request(`source-${suffix}`, { timeline: source, codec, output, width: 64, height: 32 }));
    assert.equal(made.code, 0, made.stderr);
    clips.push(output);
  }
  const backdrop = solid(path.join(dir, "backdrop.png"), 90, 160, GREY);
  for (const clip of clips) {
    const name = `hold-${path.extname(clip).slice(1)}`;
    const file = timelineV2(name, [
      { type: "image", image: path.join(dir, "magenta.png"), duration_frames: 2, motion: "static", transition: "cut" },
      clipEntry(clip, {
        duration_frames: 10,
        frames: 6,
        fps: 5,
        width: 64,
        height: 32,
        fit: "cover",
        focus: [0.5, 0.5],
        retime: "hold",
        region: { x: 0, y: 0, width: 1, height: 0.5 },
        backdrop,
        transition: "fade",
      }),
    ]);
    const result = await run(request(name, { timeline: file }));
    const done = last(result);
    assert.equal(result.code, 0, result.stderr + JSON.stringify(done));
    assert.ok(done.event === "done");
    const { frames } = await probe(done.output, 1, 4);
    assert.equal(frames.length, 12);
    // Hold: frame f of the item shows clip frame floor(f * 5 / 10), so the clip's 5 fps plays in real
    // time: clip frames 0,0,1,1,2,2,3,3,4,4 (red, red, red, red, green, ..., blue, blue).
    // The first 6 frames of the item fade in over magenta, so the frames after it are checked exactly.
    assert.ok(near(frames[0]![0], MAGENTA) && near(frames[0]![3], MAGENTA), "the image before the clip");
    assertColours(frames.slice(8), 0, [GREEN, GREEN, BLUE, BLUE], "the clip in the top half");
    assertColours(frames.slice(8), 3, [GREY, GREY, GREY, GREY], "the backdrop under it");
    // The last fade frame (alpha 6/7) is mostly the clip's green over magenta, mostly grey below.
    assert.ok(near(frames[7]![0], [56, 177, 56], 30), `fading in: ${JSON.stringify(frames[7]![0])}`);
    assert.ok(near(frames[7]![3], [140, 115, 140], 30), `fading in: ${JSON.stringify(frames[7]![3])}`);
  }
});

test("a clip with another frame count than the timeline says fails the render", async () => {
  const clip = gif("short", 8, 8, [RED, GREEN]);
  const output = path.join(dir, "short.mp4");
  const result = await run(request("short", { timeline: timelineV2("short", [clipEntry(clip, { duration_frames: 3, frames: 3, fps: 10 })]), output }));
  const event = last(result);
  assert.equal(result.code, 1);
  assert.ok(event.event === "error");
  assert.match(event.message, /timeline clip 1 \(item 1\) has 2 frames, the timeline says 3/);
  assert.equal(existsSync(output), false);
});

test("an unknown timeline version or item type fails before rendering", async () => {
  const clip = gif("one", 8, 8, [RED]);
  for (const [name, body, message] of [
    ["v3", { version: 3, items: [clipEntry(clip, { duration_frames: 1, frames: 1, fps: 1 })] }, /unknown render timeline version 3/],
    ["sound", { version: 2, items: [{ type: "sound", duration_frames: 1 }] }, /unknown timeline item type "sound"/],
    ["avi", { version: 2, items: [clipEntry(path.join(dir, "x.avi"), { duration_frames: 1, frames: 1, fps: 1 })] }, /\.avi is not a clip type/],
    ["region", { version: 2, items: [clipEntry(clip, { duration_frames: 1, frames: 1, fps: 1, region: { x: 0.5, y: 0, width: 0.6, height: 1 } })] }, /region must lie inside/],
  ] as const) {
    const file = path.join(dir, `${name}.json`);
    writeFileSync(file, JSON.stringify(body));
    const result = await run(request(name, { timeline: file }));
    const event = last(result);
    assert.equal(result.code, 1, name);
    assert.ok(event.event === "error", name);
    assert.match(event.message, message);
  }
});
