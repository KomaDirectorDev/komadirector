import assert from "node:assert/strict";
import { test } from "node:test";
import { clipFramesAt } from "@komadirector/timeline-frame";
import { isImageClip, previewClip } from "../../src/workspaces/timeline/clip-reader.ts";
import { findGapClip } from "../../src/workspaces/timeline/model.ts";
import {
  type Cut,
  type TimelineItem,
  IMAGE_SMOOTHING_QUALITY,
  MAX_PREVIEW_WIDTH,
  ZOOM_SCALE,
  TRANSITION_FRAMES,
  ZOOM_TRANSITION_SCALE,
  contiguous,
  drawTimelineFrame,
  ease,
  frameItem,
  formatTimecode,
  itemAt,
  itemSource,
  placeImage,
  preloadWindow,
  timelineFrame,
  previewImageWidth,
  stageSize,
  totalFrames,
  transitionFrames,
  zoomRect,
} from "../../src/workspaces/timeline/preview-model.ts";

function item(ref: string, timeFrames: number, durationFrames: number, extra: Partial<TimelineItem> = {}): TimelineItem {
  return { ref, timeFrames, durationFrames, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null, ...extra };
}

const timeline = [
  item("c1", 0, 24, { motion: "zoom_in" }),
  item("gaps/a.png", 24, 12, { transition: "fade" }),
  item("c2", 36, 24, { transition: "zoom", motion: "pan_rtl" }),
];

test("total length and the item at each frame follow timeFrames and durationFrames", () => {
  assert.equal(totalFrames(timeline), 60);
  assert.equal(totalFrames([]), 0);
  assert.equal(itemAt(timeline, 0), 0);
  assert.equal(itemAt(timeline, 23), 0);
  assert.equal(itemAt(timeline, 24), 1);
  assert.equal(itemAt(timeline, 59), 2);
  assert.equal(itemAt(timeline, 500), 2, "past the end stays on the last item");
  assert.equal(itemAt([], 0), -1);
});

test("a cut shows one layer whose progress runs from 0 to 1 over the item", () => {
  assert.deepEqual(timelineFrame(timeline, 0), { index: 0, layers: [{ index: 0, progress: 0, frame: 0, opacity: 1, zoom: 1 }] });
  assert.equal(timelineFrame(timeline, 23).layers[0]!.progress, 1);
  assert.equal(timelineFrame([item("x", 0, 1)], 0).layers[0]!.progress, 1);
  assert.deepEqual(timelineFrame([], 0), { index: -1, layers: [] });
});

test("fade blends into the item it starts, with render.fake-gif's steps", () => {
  const length = transitionFrames(12);
  assert.equal(length, TRANSITION_FRAMES);
  assert.equal(length, 6, "render.fake-gif's default fade_frames");
  const alphas: number[] = [];
  for (let f = 24; f < 24 + length; f++) {
    const { index, layers } = timelineFrame(timeline, f);
    assert.equal(index, 1);
    assert.equal(layers.length, 2);
    assert.deepEqual(layers[0], { index: 0, progress: 1, frame: 23, opacity: 1, zoom: 1 }, "the previous item holds its end pose");
    assert.equal(layers[1]!.zoom, 1);
    alphas.push(layers[1]!.opacity);
  }
  assert.deepEqual(alphas, [1, 2, 3, 4, 5, 6].map((n) => n / 7));
  assert.equal(timelineFrame(timeline, 24 + length).layers.length, 1, "after the fade only the new item");
});

test("a fade is never longer than the item, and the first item never blends", () => {
  assert.equal(transitionFrames(2), 2);
  assert.equal(transitionFrames(1), 1);
  const first = [item("c1", 0, 10, { transition: "fade" })];
  assert.equal(timelineFrame(first, 0).layers.length, 1);
});

test("zoom transition scales the incoming item down to 1 while it fades in", () => {
  const start = timelineFrame(timeline, 36).layers[1]!;
  const end = timelineFrame(timeline, 41).layers[1]!;
  assert.ok(start.zoom < ZOOM_TRANSITION_SCALE && start.zoom > end.zoom && end.zoom > 1);
});

test("unknown transitions and motions play as cut and static", () => {
  const odd = [item("c1", 0, 10), item("c2", 10, 10, { transition: "wipe", motion: "spin" })];
  assert.equal(timelineFrame(odd, 10).layers.length, 1);
  const stage = { width: 90, height: 160 };
  const image = { width: 100, height: 100 };
  assert.deepEqual(placeImage(stage, image, "spin", 0.7), placeImage(stage, image, "static", 0));
});

test("static fits the image; zoom_in grows it around the centre", () => {
  const stage = { width: 90, height: 160 };
  const image = { width: 200, height: 100 };
  assert.deepEqual(placeImage(stage, image, "static", 0.5), { x: 0, y: 57.5, width: 90, height: 45 });
  const end = placeImage(stage, image, "zoom_in", 1);
  assert.ok(Math.abs(end.width - 90 * ZOOM_SCALE) < 1e-9);
  assert.ok(Math.abs(end.x + end.width / 2 - 45) < 1e-9 && Math.abs(end.y + end.height / 2 - 80) < 1e-9);
  assert.deepEqual(placeImage(stage, image, "zoom_out", 0), end);
});

test("pan_rtl fills the height and travels from the right edge to the left edge", () => {
  const stage = { width: 90, height: 160 };
  const image = { width: 300, height: 100 };
  const start = placeImage(stage, image, "pan_rtl", 0);
  const end = placeImage(stage, image, "pan_rtl", 1);
  assert.equal(start.height, 160);
  assert.equal(start.width, 480);
  assert.equal(start.x + start.width, 90, "starts on the image's right edge");
  assert.ok(end.x === 0, "ends on its left edge");
  assert.deepEqual(placeImage(stage, image, "pan_ltr", 0), end);
  assert.deepEqual(placeImage(stage, image, "pan_left", 0.3), placeImage(stage, image, "pan_rtl", 0.3));
});

test("tilt_down fills the width and travels from top to bottom; a fitting axis still gets room", () => {
  const stage = { width: 90, height: 160 };
  const tall = { width: 50, height: 200 };
  const start = placeImage(stage, tall, "tilt_down", 0);
  const end = placeImage(stage, tall, "tilt_down", 1);
  assert.ok(start.y === 0);
  assert.equal(end.y + end.height, 160);
  assert.deepEqual(placeImage(stage, tall, "tilt_up", 1), start);
  // A narrow image pans across the margin even though it already fits the height.
  const narrow = placeImage(stage, { width: 20, height: 100 }, "pan_rtl", 0);
  assert.ok(narrow.width < stage.width && narrow.height > stage.height);
});

test("easing starts and ends gently and clamps", () => {
  assert.equal(ease(0), 0);
  assert.equal(ease(1), 1);
  assert.equal(ease(0.5), 0.5);
  assert.equal(ease(-1), 0);
  assert.equal(ease(2), 1);
  assert.ok(ease(0.1) < 0.1);
});

test("zoomRect scales around the stage centre", () => {
  const stage = { width: 100, height: 100 };
  const rect = { x: 0, y: 0, width: 100, height: 100 };
  assert.equal(zoomRect(rect, stage, 1), rect);
  assert.deepEqual(zoomRect(rect, stage, 2), { x: -50, y: -50, width: 200, height: 200 });
});

test("stage keeps the project aspect ratio inside the box", () => {
  assert.deepEqual(stageSize({ width: 800, height: 400 }, { width: 1080, height: 1920 }), { width: 225, height: 400 });
  assert.deepEqual(stageSize({ width: 300, height: 400 }, { width: 1920, height: 1080 }), { width: 300, height: 168 });
  assert.deepEqual(stageSize({ width: 0, height: 400 }, { width: 1080, height: 1920 }), { width: 0, height: 0 });
});

test("image requests are sized to the stage and capped", () => {
  const stage = { width: 225, height: 400 };
  // Stage width × the largest motion scale (1.15) × the zoom transition's start scale (1.2).
  assert.equal(previewImageWidth(stage, 1, "static"), Math.ceil(225 * 1.15 * 1.2));
  assert.equal(previewImageWidth(stage, 2, "zoom_in"), Math.ceil(450 * 1.15 * 1.2));
  assert.equal(previewImageWidth(stage, 1, "tilt_down"), previewImageWidth(stage, 1, "static"));
  assert.equal(previewImageWidth(stage, Number.NaN, "static"), previewImageWidth(stage, 1, "static"));
  // A pan is drawn as wide as the panel at stage height: ask for the cap.
  for (const motion of ["pan_rtl", "pan_left", "pan_ltr", "pan_right"]) {
    assert.equal(previewImageWidth(stage, 1, motion), MAX_PREVIEW_WIDTH);
  }
  assert.equal(previewImageWidth({ width: 900, height: 1600 }, 2, "static"), MAX_PREVIEW_WIDTH);
});

test("cut refs use the cut (derived when present); other refs are project files", () => {
  const cuts = new Map<string, Cut>([
    ["c1", { id: "c1", src: "cuts/c1.png", name: null, derived: null, preprocess: [] }],
    ["c2", { id: "c2", src: "cuts/c2.png", name: null, derived: "derived/c2.png", preprocess: [] }],
  ]);
  assert.deepEqual(itemSource("c1", cuts), { kind: "cut", cutId: "c1", derived: false });
  assert.deepEqual(itemSource("c2", cuts), { kind: "cut", cutId: "c2", derived: true });
  assert.deepEqual(itemSource("gaps/a.png", cuts), { kind: "file", relPath: "gaps/a.png" });
});

test("preload keeps one item behind and two ahead", () => {
  assert.deepEqual(preloadWindow(5, 0), [0, 1, 2]);
  assert.deepEqual(preloadWindow(5, 2), [1, 2, 3, 4]);
  assert.deepEqual(preloadWindow(5, 4), [3, 4]);
  assert.deepEqual(preloadWindow(0, -1), []);
});

test("with loop on, the preload window wraps so the first items are ready at the wrap", () => {
  assert.deepEqual(preloadWindow(5, 3, true), [2, 3, 4, 0]);
  assert.deepEqual(preloadWindow(5, 4, true), [3, 4, 0, 1]);
  assert.deepEqual(preloadWindow(5, 2, true), [1, 2, 3, 4]);
  assert.deepEqual(preloadWindow(2, 1, true), [0, 1], "no duplicates in a short timeline");
  assert.deepEqual(preloadWindow(1, 0, true), [0]);
  assert.deepEqual(preloadWindow(0, -1, true), []);
});

test("timecode shows minutes, seconds and frames", () => {
  assert.equal(formatTimecode(0, 24), "0:00.00");
  assert.equal(formatTimecode(24 * 61 + 5, 24), "1:01.05");
  assert.equal(formatTimecode(7, 8), "0:00.7");
  assert.equal(formatTimecode(-3, 30), "0:00.00");
});

test("drawTimelineFrame clears to black and draws each layer with its opacity", () => {
  type Img = { width: number; height: number; name: string };
  const calls: string[] = [];
  const context = {
    globalAlpha: 1,
    imageSmoothingEnabled: false,
    imageSmoothingQuality: "high" as ImageSmoothingQuality,
    fillStyle: "" as string | CanvasGradient | CanvasPattern,
    fillRect: (x: number, y: number, w: number, h: number) => calls.push(`fill ${String(context.fillStyle)} ${x},${y},${w},${h}`),
    drawImage: (image: Img, x: number, y: number, w: number, h: number) =>
      calls.push(`draw ${image.name} a=${context.globalAlpha.toFixed(3)} ${[x, y, w, h].map((v) => v.toFixed(1)).join(",")}`),
    // Only clip items clip the canvas.
    save: () => undefined,
    restore: () => undefined,
    beginPath: () => undefined,
    rect: () => undefined,
    clip: () => undefined,
  };
  const images: Img[] = timeline.map(({ ref }) => ({ width: 100, height: 100, name: ref }));
  const size = { width: 100, height: 100 };
  assert.equal(drawTimelineFrame(context, size, timeline, 25, (i) => images[i]), true);
  assert.equal(context.imageSmoothingEnabled, true);
  assert.equal(context.imageSmoothingQuality, IMAGE_SMOOTHING_QUALITY);
  assert.deepEqual(calls, [
    "fill #000 0,0,100,100",
    "draw c1 a=1.000 -7.5,-7.5,115.0,115.0", // zoom_in holds its end pose
    "draw gaps/a.png a=0.286 0.0,0.0,100.0,100.0",
  ]);
  assert.equal(context.globalAlpha, 1);
  calls.length = 0;
  assert.equal(drawTimelineFrame(context, size, timeline, 25, (i) => (i === 0 ? null : images[i])), false,
    "a missing image leaves the frame incomplete");
  assert.deepEqual(calls, ["fill #000 0,0,100,100", "draw gaps/a.png a=0.286 0.0,0.0,100.0,100.0"]);
});

test("contiguous plays items back to back in list order, like RenderTimeline", () => {
  assert.equal(contiguous(timeline)[1], timeline[1], "an already contiguous item is kept as is");
  assert.deepEqual(contiguous(timeline), timeline);
  const gappy = [item("a", 5, 10), item("b", 40, 5), item("c", 0, 7)];
  assert.deepEqual(contiguous(gappy).map(({ timeFrames }) => timeFrames), [0, 10, 15]);
  assert.equal(totalFrames(contiguous(gappy)), 22);
  assert.deepEqual(contiguous([]), []);
});

test("GIF and WebP clips decode as image sequences, MP4 and WebM as video", () => {
  assert.equal(isImageClip("runs/m1/clip.GIF"), true);
  assert.equal(isImageClip("runs/m1/clip.webp"), true);
  assert.equal(isImageClip("runs/m1/clip.mp4"), false);
  assert.equal(isImageClip("runs/m1/clip.webm"), false);
});

test("a clip item plays its gap clip with its fit and retime", () => {
  const gaps = [{ clip: null, children: [{ clip: { path: "runs/m1/clip.gif", frames: 8, fps: 8 } }] }];
  const clip = findGapClip("runs/m1/clip.gif", gaps);
  assert.deepEqual(clip, { path: "runs/m1/clip.gif", frames: 8, fps: 8 });
  const played = frameItem(item("runs/m1/clip.gif", 0, 30, { kind: "clip", fit: "cover", retime: "hold" }), clip, 30);
  assert.deepEqual(played.clip, { frames: 8, fps: 8, fit: "cover", retime: "hold", backdrop: false });
  // Unknown counts play the first frame at the project's fps; image items are unchanged.
  assert.deepEqual(frameItem(item("x.webm", 0, 30, { kind: "clip", fit: "contain", retime: "stretch" }), null, 30).clip,
    { frames: 1, fps: 30, fit: "contain", retime: "stretch", backdrop: false });
  const still = item("c1", 0, 10);
  assert.equal(frameItem(still, clip, 30), still);
  assert.equal(findGapClip("other.gif", gaps), null);
  // The drawing code picks the clip frame: 8 frames stretched over 30.
  const timeline = contiguous([played]);
  const drawnFrames: number[] = [];
  const context = { globalAlpha: 1, imageSmoothingEnabled: true, imageSmoothingQuality: "low" as ImageSmoothingQuality,
    fillStyle: "" as string | CanvasGradient | CanvasPattern, fillRect: () => undefined, drawImage: () => undefined,
    save: () => undefined, restore: () => undefined, beginPath: () => undefined, rect: () => undefined, clip: () => undefined };
  drawTimelineFrame(context, { width: 10, height: 10 }, timeline, 0, () => null, {
    fps: 30, frame: (_i, f) => (drawnFrames.push(f), { width: 4, height: 4 }), backdrop: () => null });
  drawTimelineFrame(context, { width: 10, height: 10 }, contiguous([frameItem(item("y.gif", 0, 30, { kind: "clip", fit: "contain", retime: "hold" }), clip, 30)]), 29, () => null, {
    fps: 30, frame: (_i, f) => (drawnFrames.push(f), { width: 4, height: 4 }), backdrop: () => null });
  assert.deepEqual(drawnFrames, [0, 7]);
});

test("previewClip decodes the latest request, keeps a few frames and stands in with the nearest", async () => {
  const closed: number[] = [];
  const bitmap = (n: number) => ({ n, close: () => closed.push(n) }) as unknown as ImageBitmap;
  const asked: number[] = [];
  let release: () => void = () => undefined;
  let gate = Promise.resolve();
  let updates = 0;
  const clip = previewClip({
    decode: async (index) => {
      asked.push(index);
      await gate;
      return bitmap(index);
    },
    close: () => closed.push(-1),
  }, () => updates++);
  assert.equal(clip.peek(0), null);
  gate = new Promise((resolve) => (release = resolve));
  clip.request(0);
  clip.request(1); // superseded by 2 while 0 decodes
  clip.request(2);
  release();
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(asked, [0, 2]);
  assert.equal(updates, 2);
  assert.equal(clip.peek(2)?.exact, true);
  assert.equal(clip.peek(1)?.exact, false);
  assert.equal((clip.peek(1)?.image as unknown as { n: number }).n, 0, "the nearest decoded frame, the earlier one on a tie");
  for (let i = 3; i < 10; i++) {
    clip.request(i);
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  assert.deepEqual(closed, [0, 2, 3]);
  clip.request(9); // already decoded: no work
  assert.equal(asked.at(-1), 9);
  clip.close();
  assert.equal(closed.at(-1), -1);
  clip.request(11);
  assert.equal(asked.at(-1), 9, "a closed clip decodes nothing");
});

test("the shared drawing code places a clip item's frame, region and backdrop", () => {
  const calls: string[] = [];
  const context = { globalAlpha: 1, imageSmoothingEnabled: true, imageSmoothingQuality: "low" as ImageSmoothingQuality,
    fillStyle: "" as string | CanvasGradient | CanvasPattern, fillRect: () => undefined,
    drawImage: (image: { width: number; height: number; name?: string }, x: number, y: number, w: number, h: number) =>
      calls.push(`draw ${image.name ?? "?"} ${x},${y},${w},${h}`),
    save: () => undefined, restore: () => undefined, beginPath: () => undefined,
    rect: (x: number, y: number, w: number, h: number) => calls.push(`rect ${x},${y},${w},${h}`), clip: () => undefined };
  const clip = { frames: 4, fps: 8, fit: "cover", focus: [0, 0.5] as [number, number], retime: "hold", backdrop: true,
    region: { x: 0, y: 0, width: 1, height: 0.5 } };
  const timeline = contiguous([{ ...item("c1", 0, 3), clip }, item("c2", 3, 3, { transition: "fade" })]);
  assert.deepEqual(clipFramesAt(timeline, 2, 30), [{ index: 0, sourceFrame: 0 }]);
  const sources = { fps: 30, frame: (_i: number, f: number) => ({ width: 200, height: 100, name: `f${f}` }),
    backdrop: () => ({ width: 100, height: 200, name: "bd" }) };
  assert.equal(drawTimelineFrame(context, { width: 100, height: 200 }, timeline, 1, () => null, sources), true);
  assert.deepEqual(calls, ["rect 0,0,100,200", "rect 0,0,100,100", "draw bd 0,0,100,200", "rect 0,0,100,100", "draw f0 0,0,200,100"]);
});
