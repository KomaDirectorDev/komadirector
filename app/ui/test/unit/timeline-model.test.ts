import assert from "node:assert/strict";
import { test } from "node:test";
import {
  type TimelineItem,
  MOTIONS,
  clipInfo,
  droppedEditsText,
  focusAt,
  gapDurationHint,
  indexOfKey,
  itemGapContext,
  itemKey,
  itemImage,
  itemSummary,
  isClipItem,
  optionsWith,
  parseFrames,
  presetLabel,
  secondsToFrames,
  totalFrames,
  transitionGap,
  gapTransitionSource,
} from "../../src/workspaces/timeline/model.ts";

const item = (ref: string, timeFrames: number, durationFrames: number): TimelineItem => ({
  ref,
  timeFrames,
  durationFrames,
  motion: "static",
  transition: "cut",
  focus: null,
  edited: [],
  kind: "image",
  fit: null,
  retime: null,
});

test("durations parse as whole positive frames", () => {
  assert.equal(parseFrames("48"), 48);
  for (const bad of ["", " ", "0", "-3", "2.5", "abc"]) assert.equal(parseFrames(bad), null, bad);
  assert.equal(secondsToFrames("2", 24), 48);
  assert.equal(secondsToFrames("0.01", 24), 1); // never below one frame
  assert.equal(secondsToFrames("1.234", 30), 37);
  for (const bad of ["", "0", "-1", "x"]) assert.equal(secondsToFrames(bad, 30), null, bad);
});

test("a click becomes a focus point inside the image", () => {
  assert.deepEqual(focusAt(60, 30, 240, 120), [0.25, 0.25]);
  assert.deepEqual(focusAt(-5, 500, 240, 120), [0, 1]);
  assert.deepEqual(focusAt(1, 2, 3, 0), [0.333, 0.5]);
});

test("options keep an unknown current value, and labels read as words", () => {
  assert.deepEqual(optionsWith(MOTIONS, "zoom_in"), [...MOTIONS]);
  assert.deepEqual(optionsWith(["cut", "fade"], "zoom"), ["cut", "fade", "zoom"]);
  assert.equal(presetLabel("tilt_down"), "tilt down");
});

test("an item shows its cut (derived when there is one) or its chosen file", () => {
  const cuts = [{ id: "c001", derived: "derived/c001.png" }, { id: "c002", derived: null }];
  assert.deepEqual(itemImage(item("c001", 0, 1), cuts), { kind: "cut", cutId: "c001", derived: true });
  assert.deepEqual(itemImage(item("c002", 0, 1), cuts), { kind: "cut", cutId: "c002", derived: false });
  assert.deepEqual(itemImage(item("gaps/a.png", 0, 1), cuts), { kind: "file", relPath: "gaps/a.png" });
});

test("the timeline ends after its last item", () => {
  assert.equal(totalFrames([]), 0);
  assert.equal(totalFrames([item("a", 0, 30), item("b", 30, 12)]), 42);
});

test("a selection follows its item by ref and occurrence", () => {
  const before = [{ ref: "c001" }, { ref: "gaps/a.png" }, { ref: "c002" }, { ref: "gaps/a.png" }];
  const key = itemKey(before, 3);
  assert.deepEqual(key, { ref: "gaps/a.png", occurrence: 1 });
  assert.equal(itemKey(before, 9), null);
  const after = [{ ref: "c003" }, ...before];
  assert.equal(indexOfKey(after, key), 4);
  assert.equal(indexOfKey(after.slice(0, 3), key), -1);
  assert.equal(indexOfKey(after, null), -1);
});

test("dropped edits read as item labels and field names", () => {
  const text = droppedEditsText(
    [
      { ref: "gaps/a.png", edited: ["durationFrames", "transition"] },
      { ref: "c001", edited: ["focus"] },
    ],
    (ref) => (ref === "c001" ? "page1.png" : ref.split("/").at(-1)!),
  );
  assert.equal(text, "a.png (duration, transition); page1.png (focus)");
});

test("a cut that directly follows its gap takes the transition from the gap", () => {
  const cutIds = ["c001", "c002", "c003"];
  const timeline = [{ ref: "c001" }, { ref: "c002" }, { ref: "gaps/a.png" }, { ref: "c003" }];
  assert.equal(transitionGap(timeline, cutIds, 0), null);
  assert.deepEqual(transitionGap(timeline, cutIds, 1), ["c001", "c002"]);
  assert.equal(transitionGap(timeline, cutIds, 2), null);
  assert.equal(transitionGap(timeline, cutIds, 3), null); // a chosen image plays in between
  assert.equal(transitionGap([{ ref: "c002" }, { ref: "c001" }], cutIds, 1), null); // not adjacent
});

test("the gap is named as the source only while it holds a transition", () => {
  const cutIds = ["c001", "c002"];
  const timeline = [{ ref: "c001" }, { ref: "c002" }];
  assert.equal(gapTransitionSource(timeline, cutIds, [], 1), null); // no gap yet
  assert.equal(gapTransitionSource(timeline, cutIds, [{ after: "c001", before: "c002", transition: null }], 1), null);
  // A storyboard fade kept on the item (no gap transition) is not credited to the gap.
  assert.equal(gapTransitionSource(timeline, cutIds, [{ after: "c001", before: "c002" }], 1), null);
  // A `cut` set from Fill is a transition the gap holds: the inspector names it and can clear it.
  assert.deepEqual(gapTransitionSource(timeline, cutIds, [{ after: "c001", before: "c002", transition: "cut" }], 1), ["c001", "c002"]);
  assert.deepEqual(gapTransitionSource(timeline, cutIds, [{ after: "c001", before: "c002", transition: "fade" }], 1), ["c001", "c002"]);
});

test("clip items show their fit, not a motion, and describe their clip", () => {
  const clipItem: TimelineItem = { ...item("runs/m1/clip.gif", 0, 10), kind: "clip", fit: "cover", retime: "stretch" };
  assert.equal(isClipItem(clipItem), true);
  assert.equal(isClipItem({ kind: "image" }), false);
  assert.equal(itemSummary(clipItem), "clip · cover");
  assert.equal(itemSummary({ ...item("c001", 0, 10), kind: "image", motion: "zoom_in" }), "zoom in");
  const clip = { path: "runs/m1/clip.gif", frames: 8, fps: 8, width: 64, height: 40, upscaled: null };
  const gaps = [{ clip: null, children: [{ clip, children: [] }] }];
  assert.equal(clipInfo("runs/m1/clip.gif", gaps), "8 frames · 8 fps · 64×40");
  const upscaled = [{ clip: { ...clip, upscaled: { path: "runs/u1/up.gif", width: 256, height: 160 } } }];
  assert.equal(clipInfo("runs/m1/clip.gif", upscaled), "8 frames · 8 fps · 64×40 · upscaled to 256×160");
  assert.equal(clipInfo("runs/other.gif", gaps), null);
  assert.equal(droppedEditsText([{ ref: "runs/m1/clip.gif", edited: ["fit", "retime"] }], (ref) => ref.split("/").at(-1)!), "clip.gif (fit, retime)");
});

test("itemGapContext identifies items inside a gap and what boundary a duration edit moves", () => {
  const cutIds = ["c001", "c002", "c003"];
  const timeline = [
    item("c001", 0, 60),
    item("c001", 60, 10), // hold inside c001 -> c002 before key k1
    item("gaps/k1.png", 70, 10),
    item("gaps/ib.png", 80, 10),
    item("c002", 90, 60),
    item("c003", 150, 60),
  ];
  const keys = [{ source: "gaps/k1.png" }];
  assert.equal(itemGapContext(timeline, cutIds, keys, 0), null);
  assert.equal(itemGapContext(timeline, cutIds, keys, 4), null);
  assert.equal(itemGapContext(timeline, cutIds, keys, 5), null);

  const holdCtx = itemGapContext(timeline, cutIds, keys, 1)!;
  assert.deepEqual(holdCtx, { after: "c001", before: "c002", lengthFrames: 30, nextBoundary: "key" });
  assert.equal(gapDurationHint(holdCtx, (id) => id), "inside gap c001 → c002 · moves the next key");

  const keyCtx = itemGapContext(timeline, cutIds, keys, 2)!;
  assert.deepEqual(keyCtx, { after: "c001", before: "c002", lengthFrames: 30, nextBoundary: "image" });
  assert.equal(gapDurationHint(keyCtx, (id) => id), "inside gap c001 → c002 · moves the next image");

  const lastCtx = itemGapContext(timeline, cutIds, keys, 3)!;
  assert.deepEqual(lastCtx, { after: "c001", before: "c002", lengthFrames: 30, nextBoundary: "end" });
  assert.equal(gapDurationHint(lastCtx, (id) => id), "inside gap c001 → c002 · moves the gap end");
});
