import assert from "node:assert/strict";
import test from "node:test";
import {
  type FrameClip,
  type FrameItem,
  IMAGE_SMOOTHING_QUALITY,
  clipFramesAt,
  clipRegionRect,
  clipSourceFrame,
  contiguous,
  drawTimelineFrame,
  itemsAt,
  placeClip,
  placeImage,
  timelineFrame,
  totalFrames,
  transitionFrames,
} from "../src/index.ts";

const item = (durationFrames: number, motion = "static", transition = "cut"): FrameItem => ({
  durationFrames,
  timeFrames: 0,
  motion,
  transition,
});

test("contiguous places items back to back in list order", () => {
  const timeline = contiguous([item(10), item(5), item(3)]);
  assert.deepEqual(
    timeline.map((i) => i.timeFrames),
    [0, 10, 15],
  );
  assert.equal(totalFrames(timeline), 18);
});

test("a fade blends into the item it starts, over at most TRANSITION_FRAMES of that item", () => {
  const timeline = contiguous([item(10), item(10, "static", "fade"), item(3, "static", "fade")]);
  assert.deepEqual(itemsAt(timeline, 9), [0]);
  const first = timelineFrame(timeline, 10);
  assert.deepEqual(
    first.layers.map((l) => [l.index, l.opacity]),
    [
      [0, 1],
      [1, 1 / 7],
    ],
  );
  assert.deepEqual(itemsAt(timeline, 16), [1]);
  assert.equal(transitionFrames(3), 3);
  assert.deepEqual(itemsAt(timeline, 22), [1, 2]);
  // Unknown transitions are cuts.
  assert.deepEqual(itemsAt(contiguous([item(4), item(4, "static", "wipe")]), 4), [1]);
});

test("pan_rtl starts on the image's right edge and ends on its left", () => {
  const stage = { width: 90, height: 160 };
  const wide = { width: 400, height: 100 };
  const start = placeImage(stage, wide, "pan_rtl", 0);
  const end = placeImage(stage, wide, "pan_rtl", 1);
  assert.equal(start.height, 160);
  assert.equal(start.x, stage.width - start.width);
  assert.equal(end.x + 0, 0);
  // Unknown motion is static: the whole image, centred.
  const still = placeImage(stage, wide, "wobble", 0.5);
  assert.equal(still.width, 90);
  assert.equal(still.y, (160 - still.height) / 2);
});

test("still-image focus shifts the crop within the available overflow", () => {
  const stage = { width: 100, height: 200 };
  const tall = { width: 50, height: 100 };
  const centre = placeImage(stage, tall, "zoom_in", 1);
  assert.deepEqual(placeImage(stage, tall, "zoom_in", 1, [0.5, 0.5]), centre);
  const left = placeImage(stage, tall, "zoom_in", 1, [0.1, 0.2]);
  const right = placeImage(stage, tall, "zoom_in", 1, [0.9, 0.8]);
  assert.deepEqual([left.x, left.y], [0, 0]);
  assert.deepEqual([right.x, right.y], [stage.width - right.width, stage.height - right.height]);

  const wide = { width: 200, height: 100 };
  const focus = [0.25, 0.5] as const;
  const mid = placeImage(stage, wide, "pan_rtl", 0.5, focus);
  assert.equal(mid.x + mid.width * focus[0], stage.width / 2);
  for (const end of [0, 1]) {
    assert.deepEqual(placeImage(stage, wide, "pan_rtl", end, focus), placeImage(stage, wide, "pan_rtl", end));
  }
});

interface Picture {
  width: number;
  height: number;
  name?: string;
}

/** A 2D context that records what is drawn. */
function recorder() {
  const calls: string[] = [];
  const context = {
    globalAlpha: 1,
    imageSmoothingEnabled: false,
    imageSmoothingQuality: "high" as ImageSmoothingQuality,
    fillStyle: "" as string | CanvasGradient | CanvasPattern,
    fillRect: (x: number, y: number, w: number, h: number) => calls.push(`fill ${String(context.fillStyle)} ${x},${y},${w},${h}`),
    drawImage: (image: Picture, x: number, y: number, w: number, h: number) =>
      calls.push(`draw${image.name ? ` ${image.name}` : ""} ${context.globalAlpha.toFixed(3)} ${x},${y},${w},${h}`),
    save: () => calls.push("save"),
    restore: () => calls.push("restore"),
    beginPath: () => calls.push("path"),
    rect: (x: number, y: number, w: number, h: number) => calls.push(`rect ${x},${y},${w},${h}`),
    clip: (rule?: CanvasFillRule) => calls.push(`clip${rule ? ` ${rule}` : ""}`),
  };
  return { calls, context };
}

test("drawTimelineFrame clears to black and reports missing images", () => {
  const { calls, context } = recorder();
  const timeline = contiguous([item(4), item(4, "static", "fade")]);
  const image = { width: 10, height: 10 };
  assert.equal(drawTimelineFrame(context, { width: 20, height: 40 }, timeline, 4, () => image), true);
  assert.equal(context.imageSmoothingEnabled, true);
  assert.equal(context.imageSmoothingQuality, IMAGE_SMOOTHING_QUALITY);
  assert.deepEqual(calls, ["fill #000 0,0,20,40", "draw 1.000 0,10,20,20", "draw 0.200 0,10,20,20"]);
  assert.equal(context.globalAlpha, 1);
  assert.equal(drawTimelineFrame(context, { width: 20, height: 40 }, timeline, 4, (i) => (i === 0 ? image : null)), false);
});

const clip = (overrides: Partial<FrameClip> = {}): FrameClip => ({
  frames: 10,
  fps: 10,
  fit: "contain",
  retime: "stretch",
  backdrop: false,
  ...overrides,
});
const clipItem = (durationFrames: number, c: FrameClip, transition = "cut"): FrameItem => ({
  ...item(durationFrames, "static", transition),
  clip: c,
});

test("clipSourceFrame matches the core's ClipEntry.source_frame", () => {
  // stretch: 10 clip frames over 20 output frames, each shown twice; over 5, every other one.
  assert.deepEqual([0, 1, 2, 19].map((f) => clipSourceFrame(clip(), 20, f, 30)), [0, 0, 1, 9]);
  assert.deepEqual([0, 1, 4].map((f) => clipSourceFrame(clip(), 5, f, 30)), [0, 2, 8]);
  // hold: the clip at its own 10 fps in a 30 fps render, its last frame held.
  const hold = clip({ retime: "hold" });
  assert.deepEqual([0, 2, 3, 29, 30, 90].map((f) => clipSourceFrame(hold, 100, f, 30)), [0, 0, 1, 9, 9, 9]);
  // Unknown retime is stretch.
  assert.equal(clipSourceFrame(clip({ retime: "bounce" }), 20, 19, 30), 9);
});

test("placeClip: contain fits inside the region, cover fills it around the focus", () => {
  const stage = { width: 100, height: 200 };
  const whole = clipRegionRect(stage, null);
  assert.deepEqual(whole, { x: 0, y: 0, width: 100, height: 200 });
  const wide = { width: 200, height: 100 };
  assert.deepEqual(placeClip(whole, wide, "contain"), { x: 0, y: 75, width: 100, height: 50 });
  // cover: 400x200 for a 100x200 region; centred by default, the focus moves the crop.
  assert.deepEqual(placeClip(whole, wide, "cover"), { x: -150, y: 0, width: 400, height: 200 });
  assert.deepEqual(placeClip(whole, wide, "cover", [0, 0.5]), { x: 0, y: 0, width: 400, height: 200 });
  assert.deepEqual(placeClip(whole, wide, "cover", [1, 0.5]), { x: -300, y: 0, width: 400, height: 200 });
  // A region: the top half of the stage, in whole pixels.
  const top = clipRegionRect(stage, { x: 0, y: 0, width: 1, height: 0.5 });
  assert.deepEqual(top, { x: 0, y: 0, width: 100, height: 100 });
  assert.deepEqual(placeClip(top, wide, "contain"), { x: 0, y: 25, width: 100, height: 50 });
  assert.deepEqual(clipRegionRect(stage, { x: 0.25, y: 0.5, width: 0.5, height: 0.25 }), { x: 25, y: 100, width: 50, height: 50 });
  // Unknown fit is contain.
  assert.deepEqual(placeClip(whole, wide, "stretch"), placeClip(whole, wide, "contain"));
});

test("a clip item draws the retimed clip frame in its region over the backdrop", () => {
  const { calls, context } = recorder();
  const timeline = contiguous([
    item(4),
    clipItem(10, clip({ backdrop: true, region: { x: 0, y: 0, width: 1, height: 0.5 } }), "fade"),
  ]);
  const frames: number[] = [];
  const sources = {
    fps: 30,
    frame: (index: number, sourceFrame: number) => {
      assert.equal(index, 1);
      frames.push(sourceFrame);
      return { width: 200, height: 100, name: `clip${sourceFrame}` };
    },
    backdrop: () => ({ width: 100, height: 100, name: "backdrop" }),
  };
  const still = { width: 10, height: 10, name: "still" };
  const size = { width: 100, height: 200 };
  // Frame 10 of the timeline is frame 6 of the clip item, after the fade: clip frame 6.
  assert.deepEqual(clipFramesAt(timeline, 10, 30), [{ index: 1, sourceFrame: 6 }]);
  assert.equal(drawTimelineFrame(context, size, timeline, 10, () => still, sources), true);
  assert.deepEqual(calls, [
    "fill #000 0,0,100,200",
    // The backdrop letterboxed over the stage, except where the clip is...
    "save", "path", "rect 0,50,100,100", "rect 0,25,100,50", "clip evenodd", "draw backdrop 1.000 0,50,100,100", "restore",
    // ...and the clip frame, contained in the top half.
    "save", "path", "rect 0,0,100,100", "clip", "draw clip6 1.000 0,25,100,50", "restore",
  ]);
  assert.deepEqual(frames, [6]);

  // In the fade, the still and the clip's first frame.
  calls.length = 0;
  assert.equal(drawTimelineFrame(context, size, timeline, 4, () => still, sources), true);
  assert.equal(calls.filter((c) => c.startsWith("draw")).length, 3);
  assert.ok(calls.includes("draw clip0 0.143 0,25,100,50"), calls.join("\n"));
  assert.equal(context.globalAlpha, 1);

  // Without clip sources, or without the frame or backdrop, the frame is incomplete.
  assert.equal(drawTimelineFrame(context, size, timeline, 10, () => still), false);
  assert.equal(drawTimelineFrame(context, size, timeline, 10, () => still, { ...sources, frame: () => null }), false);
  assert.equal(drawTimelineFrame(context, size, timeline, 10, () => still, { ...sources, backdrop: () => undefined }), false);
});

test("an item after a clip fades in over the clip's last frame", () => {
  const timeline = contiguous([clipItem(6, clip({ frames: 3 })), item(6, "static", "fade")]);
  assert.deepEqual(clipFramesAt(timeline, 6, 30), [{ index: 0, sourceFrame: 2 }]);
  assert.deepEqual(clipFramesAt(timeline, 2, 30), [{ index: 0, sourceFrame: 1 }]);
  assert.deepEqual(clipFramesAt(timeline, 12, 30), []);
  const { calls, context } = recorder();
  const sources = { fps: 30, frame: (_i: number, f: number) => ({ width: 10, height: 10, name: `clip${f}` }), backdrop: () => null };
  assert.equal(drawTimelineFrame(context, { width: 10, height: 10 }, timeline, 6, () => ({ width: 10, height: 10, name: "still" }), sources), true);
  assert.deepEqual(calls.filter((c) => c.startsWith("draw")), ["draw clip2 1.000 0,0,10,10", "draw still 0.143 0,0,10,10"]);
});

test("a cover clip is cropped to its region", () => {
  const { calls, context } = recorder();
  const timeline = contiguous([clipItem(2, clip({ fit: "cover", focus: [1, 0.5] }))]);
  const sources = { fps: 30, frame: () => ({ width: 200, height: 100 }), backdrop: () => null };
  assert.equal(drawTimelineFrame(context, { width: 100, height: 200 }, timeline, 0, () => null, sources), true);
  assert.deepEqual(calls.slice(1), ["save", "path", "rect 0,0,100,200", "clip", "draw 1.000 -300,0,400,200", "restore"]);
});
