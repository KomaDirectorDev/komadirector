// Measures render.webcodecs on a 10 s 1080x1920 30 fps timeline:
//   node scripts/bench.mts [--runs 3] [--codec avc|vp9] [--hardware]
// Three procedurally drawn line-art cards (no third-party artwork): a wide one panning right to
// left, a square one zooming in after a fade, a tall one tilting down after a fade (105 + 90 + 105
// frames). Each run starts the built runtime (dist/main.cjs) as the plugin does, never shown, and
// reports the wall time from process start to exit and from the `started` event to `done`.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { cpus, tmpdir, totalmem } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { parseArgs } from "node:util";
import { PNG } from "pngjs";
import { guardDialogs } from "../../test/native-dialogs.ts";
import type { RenderEvent, RenderRequest } from "../src/protocol.ts";

const { values } = parseArgs({
  options: { runs: { type: "string", default: "3" }, codec: { type: "string", default: "avc" }, hardware: { type: "boolean", default: false } },
});
const root = path.resolve(import.meta.dirname, "..");
const electron = createRequire(import.meta.url)("electron") as unknown as string;
const dir = mkdtempSync(path.join(tmpdir(), "komadirector-render-bench-"));

/** Hatching, speed lines, a panel border and a silhouette: line-art entropy, not flat fills. */
function card(name: string, width: number, height: number, seed: number): string {
  const png = new PNG({ width, height });
  const cx = width * (0.4 + 0.2 * (seed % 2));
  const cy = height * 0.45;
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const dx = x - cx;
      const dy = y - cy;
      const angle = Math.atan2(dy, dx);
      const radius = Math.hypot(dx, dy);
      let v = 250;
      if ((x + y + seed * 7) % 9 < 1) v = 150; // hatching
      if (Math.floor((angle + Math.PI) * 60) % 3 === 0 && radius > Math.min(width, height) * 0.3) v = 40; // speed lines
      if ((dx / (width * 0.18)) ** 2 + (dy / (height * 0.3)) ** 2 < 1) v = 20 + ((x * 3 + y * 5) % 40); // silhouette
      if (x < 12 || y < 12 || x >= width - 12 || y >= height - 12) v = 0; // border
      const i = (y * width + x) * 4;
      png.data[i] = v;
      png.data[i + 1] = v;
      png.data[i + 2] = v;
      png.data[i + 3] = 255;
    }
  }
  const file = path.join(dir, name);
  writeFileSync(file, PNG.sync.write(png));
  return file;
}

const items = [
  { image: card("wide.png", 2160, 1350, 1), duration_frames: 105, motion: "pan_rtl", transition: "cut" },
  { image: card("square.png", 1600, 1600, 2), duration_frames: 90, motion: "zoom_in", transition: "fade" },
  { image: card("tall.png", 1080, 2400, 3), duration_frames: 105, motion: "tilt_down", transition: "fade" },
];
const timeline = path.join(dir, "timeline.json");
writeFileSync(timeline, JSON.stringify({ items }));

interface Measured {
  wallSec: number;
  renderSec: number;
  bytes: number;
  sha256: string;
  done: Extract<RenderEvent, { event: "done" }>;
}

async function once(index: number): Promise<Measured> {
  const ext = values.codec === "vp9" ? "webm" : "mp4";
  const req: RenderRequest = {
    version: 1,
    timeline,
    output: path.join(dir, `out-${index}.${ext}`),
    width: 1080,
    height: 1920,
    fps: 30,
    codec: values.codec === "vp9" ? "vp9" : "avc",
    hardwareAcceleration: values.hardware ? "prefer-hardware" : "prefer-software",
    bitrate: 8_000_000,
    keyFrameIntervalSec: 2,
  };
  const file = path.join(dir, `request-${index}.json`);
  writeFileSync(file, JSON.stringify(req));
  const dialogs = await guardDialogs("bench"); // bundles on the first call: before the clock starts
  const env: NodeJS.ProcessEnv = { ...process.env, ...dialogs.env };
  delete env.ELECTRON_RUN_AS_NODE;
  const t0 = performance.now();
  const child = spawn(electron, [...dialogs.args, path.join(root, "dist/main.cjs"), "--request", file], { stdio: ["ignore", "pipe", "inherit"], windowsHide: true, env });
  dialogs.watch(child);
  let started = 0;
  let done: Measured["done"] | undefined;
  let renderSec = 0;
  createInterface({ input: child.stdout }).on("line", (line) => {
    if (!line.trim()) return;
    const event = JSON.parse(line) as RenderEvent;
    if (event.event === "started") started = performance.now();
    if (event.event === "done") {
      done = event;
      renderSec = (performance.now() - started) / 1000;
    }
    if (event.event === "error") console.error(event.message);
  });
  await new Promise((resolve) => child.on("close", resolve));
  const wallSec = (performance.now() - t0) / 1000;
  if (!done) throw new Error("the render failed");
  const bytes = readFileSync(done.output);
  return { wallSec, renderSec, bytes: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex"), done };
}

try {
  const runs: Measured[] = [];
  for (let i = 0; i < Number(values.runs); i++) runs.push(await once(i));
  const first = runs[0]!.done;
  console.log(`date: ${new Date().toISOString()}`);
  console.log(`machine: ${cpus()[0]?.model ?? "?"} (${cpus().length} logical CPUs), ${(totalmem() / 2 ** 30).toFixed(1)} GiB RAM, ${process.platform} ${process.arch}`);
  console.log(`runtime: Electron ${first.electronVersion} (Chrome ${first.chromeVersion}), Mediabunny ${first.mediabunnyVersion}, ${first.codec}, ${first.hardwareAcceleration}`);
  console.log("timeline: 300 frames at 30 fps (10 s), 1080x1920, pan_rtl / fade + zoom_in / fade + tilt_down, 8 Mbit/s");
  for (const [i, r] of runs.entries()) {
    console.log(`run ${i + 1}: wall ${r.wallSec.toFixed(2)} s (process start to exit), render ${r.renderSec.toFixed(2)} s (started to done), ${r.bytes} bytes, sha256 ${r.sha256.slice(0, 16)}`);
  }
  console.log(`identical bytes across runs: ${new Set(runs.map((r) => r.sha256)).size === 1}`);
} finally {
  rmSync(dir, { recursive: true, force: true, maxRetries: 5 });
}
