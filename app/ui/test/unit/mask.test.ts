import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MaskHistory,
  clear,
  coverage,
  createMask,
  feather,
  fillPolygon,
  floodFill,
  invert,
  isEmpty,
  overlayRgba,
  stampLine,
  toGreyRgba,
  unionRect,
} from "../../src/workspaces/fill/mask.ts";

const count = (data: Uint8Array, value = 255): number => data.reduce((n, v) => n + (v === value ? 1 : 0), 0);

test("a new mask is empty and rejects bad sizes", () => {
  const mask = createMask(4, 3);
  assert.equal(mask.data.length, 12);
  assert.ok(isEmpty(mask));
  assert.throws(() => createMask(0, 3));
  assert.throws(() => createMask(2.5, 3));
});

test("the brush paints a round stamp and a stroke, and the eraser removes it", () => {
  const mask = createMask(20, 20);
  const dot = stampLine(mask, { x: 10, y: 10 }, { x: 10, y: 10 }, 3, 255);
  assert.ok(dot);
  const painted = count(mask.data);
  assert.ok(painted > 20 && painted < 40, `area ≈ π·3² = 28, got ${painted}`);
  assert.equal(mask.data[10 * 20 + 10], 255);
  assert.equal(mask.data[0], 0);

  const line = stampLine(mask, { x: 2, y: 2 }, { x: 17, y: 2 }, 1, 255);
  assert.deepEqual(line, { x: 1, y: 1, w: 18, h: 3 });
  for (let x = 2; x < 17; x++) assert.equal(mask.data[2 * 20 + x], 255, `x=${x}`);

  stampLine(mask, { x: 0, y: 0 }, { x: 19, y: 19 }, 40, 0);
  assert.ok(isEmpty(mask));
});

test("strokes outside the canvas change nothing", () => {
  const mask = createMask(10, 10);
  assert.equal(stampLine(mask, { x: -50, y: -50 }, { x: -40, y: -40 }, 2, 255), null);
  assert.ok(isEmpty(mask));
});

test("the lasso fills the inside of a polygon", () => {
  const mask = createMask(10, 10);
  const rect = fillPolygon(mask, [{ x: 2, y: 2 }, { x: 8, y: 2 }, { x: 8, y: 6 }, { x: 2, y: 6 }], 255);
  assert.deepEqual(rect, { x: 2, y: 2, w: 6, h: 4 });
  assert.equal(count(mask.data), 24);
  assert.equal(fillPolygon(mask, [{ x: 1, y: 1 }, { x: 2, y: 2 }], 255), null, "two points are no area");
  // a triangle: roughly half of its bounding box
  const tri = createMask(10, 10);
  fillPolygon(tri, [{ x: 0, y: 0 }, { x: 10, y: 0 }, { x: 0, y: 10 }], 255);
  assert.ok(Math.abs(count(tri.data) - 50) <= 6, String(count(tri.data)));
});

test("fill floods the region enclosed by painted strokes", () => {
  const mask = createMask(12, 12);
  // a closed ring
  for (const [a, b] of [
    [{ x: 2, y: 2 }, { x: 9, y: 2 }],
    [{ x: 9, y: 2 }, { x: 9, y: 9 }],
    [{ x: 9, y: 9 }, { x: 2, y: 9 }],
    [{ x: 2, y: 9 }, { x: 2, y: 2 }],
  ] as const) {
    stampLine(mask, a, b, 0.7, 255);
  }
  const ring = count(mask.data);
  const inside = floodFill(mask, { x: 5.5, y: 5.5 }, 255);
  assert.ok(inside && inside.x >= 2 && inside.x + inside.w <= 10, JSON.stringify(inside));
  assert.ok(count(mask.data) > ring);
  assert.equal(mask.data[0], 0, "outside the ring stays unmasked");
  assert.equal(floodFill(mask, { x: 5, y: 5 }, 255), null, "filling a masked pixel again changes nothing");
  assert.equal(floodFill(mask, { x: -1, y: 5 }, 255), null);
  // the outside, filled, completes the mask
  floodFill(mask, { x: 0, y: 0 }, 255);
  assert.equal(count(mask.data), 144);
});

test("invert, clear and coverage", () => {
  const mask = createMask(4, 4);
  stampLine(mask, { x: 0.5, y: 0.5 }, { x: 0.5, y: 0.5 }, 0.5, 255);
  assert.equal(coverage(mask), 1 / 16);
  invert(mask);
  assert.equal(coverage(mask), 15 / 16);
  assert.deepEqual(clear(mask), { x: 0, y: 0, w: 4, h: 4 });
  assert.ok(isEmpty(mask));
  assert.equal(clear(mask), null);
});

test("undo and redo restore only changed regions", () => {
  const mask = createMask(100, 100);
  const history = new MaskHistory(2);
  const before = mask.data.slice();
  const rect = stampLine(mask, { x: 10, y: 10 }, { x: 20, y: 10 }, 2, 255);
  history.record(mask, rect, before);
  assert.ok(history.bytes < 100, `stored ${history.bytes} bytes for a small stroke`);
  const after = mask.data.slice();

  assert.deepEqual(history.undo(mask), rect);
  assert.ok(isEmpty(mask));
  assert.ok(history.canRedo);
  history.redo(mask);
  assert.deepEqual(mask.data, after);

  // the limit drops the oldest entry; a new change clears redo
  for (let i = 0; i < 3; i++) {
    const snap = mask.data.slice();
    history.record(mask, invert(mask), snap);
  }
  assert.ok(history.undo(mask) && history.undo(mask));
  assert.equal(history.undo(mask), null);
  assert.equal(history.canRedo, true);
  history.record(mask, null, mask.data);
  assert.equal(history.canRedo, true, "recording no change keeps redo");
  const snap = mask.data.slice();
  history.record(mask, invert(mask), snap);
  assert.equal(history.canRedo, false);
});

test("feather softens the edge but keeps the inside and outside", () => {
  const mask = createMask(40, 40);
  fillPolygon(mask, [{ x: 10, y: 10 }, { x: 30, y: 10 }, { x: 30, y: 30 }, { x: 10, y: 30 }], 255);
  assert.deepEqual(feather(mask, 0), mask.data);
  const soft = feather(mask, 4);
  assert.equal(soft[20 * 40 + 20], 255, "centre stays fully masked");
  assert.equal(soft[0], 0, "far outside stays unmasked");
  const edge = soft[20 * 40 + 10]!;
  assert.ok(edge > 60 && edge < 200, `edge is grey, got ${edge}`);
  assert.ok(isEmpty(createMask(3, 3)) && count(mask.data) === 400, "the painted mask is unchanged");
});

test("export and overlay pixels", () => {
  const grey = toGreyRgba(Uint8Array.from([0, 128, 255]));
  assert.deepEqual([...grey], [0, 0, 0, 255, 128, 128, 128, 255, 255, 255, 255, 255]);
  const mask = createMask(2, 1);
  mask.data[1] = 255;
  assert.deepEqual([...overlayRgba(mask, { x: 0, y: 0, w: 2, h: 1 }, [220, 50, 50, 140])], [0, 0, 0, 0, 220, 50, 50, 140]);
  assert.deepEqual(unionRect({ x: 0, y: 0, w: 2, h: 2 }, { x: 5, y: 1, w: 1, h: 4 }), { x: 0, y: 0, w: 6, h: 5 });
  assert.equal(unionRect(null, null), null);
});
