import assert from "node:assert/strict";
import { test } from "node:test";
import {
  EMPTY_SELECTION,
  changesOrder,
  dragged,
  dropIndex,
  dropLine,
  keyboardMoveIndex,
  layout,
  moveAnnouncement,
  moveStep,
  moved,
  navigate,
  prune,
  releaseScrollTop,
  select,
  thumbDeviceWidth,
} from "../../src/workspaces/arrange/grid.ts";

const g = layout(12 * 2 + 4 * 112 + 3 * 12, "small"); // room for exactly 4 small columns

test("layout fits whole columns and stretches cells to the width", () => {
  assert.equal(g.columns, 4);
  assert.equal(g.cellWidth, 112);
  assert.equal(layout(12 * 2 + 4 * 112 + 3 * 12 + 40, "small").cellWidth, 122); // stretched
  assert.equal(layout(50, "large").columns, 1);
});

test("dropIndex: left half before, right half after, clamped to the list", () => {
  const cx = (col: number) => g.padding + col * (g.cellWidth + g.gap);
  const ry = (row: number) => g.padding + row * (g.cellHeight + g.gap) + 10;
  assert.equal(dropIndex(cx(0) + 10, ry(0), 10, g), 0);
  assert.equal(dropIndex(cx(0) + 100, ry(0), 10, g), 1);
  assert.equal(dropIndex(cx(2) + 10, ry(1), 10, g), 6);
  assert.equal(dropIndex(cx(3) + 100, ry(1), 10, g), 8);
  assert.equal(dropIndex(cx(3) + 100, ry(5), 10, g), 10); // below the last row
  assert.equal(dropIndex(-50, -50, 10, g), 0);
  assert.equal(dropIndex(5, 5, 0, g), 0);
});

test("dropLine sits in the gap before a cell, or after the last cell", () => {
  assert.equal(dropLine(0, 10, g).x, g.padding - g.gap / 2);
  assert.equal(dropLine(5, 10, g).y, g.padding + (g.cellHeight + g.gap));
  const end = dropLine(10, 10, g);
  assert.equal(end.x, g.padding + 1 * (g.cellWidth + g.gap) + g.cellWidth + g.gap / 2);
});

test("changesOrder matches the core's move semantics", () => {
  const order = ["a", "b", "c", "d"];
  assert.equal(changesOrder(order, ["b"], 1), false);
  assert.equal(changesOrder(order, ["b"], 2), false); // right after itself
  assert.equal(changesOrder(order, ["b"], 0), true);
  assert.equal(changesOrder(order, ["b", "c"], 4), true);
  assert.equal(changesOrder(order, ["a", "c"], 1), true);
});

test("releaseScrollTop: the drop line's scroll position, unless there is no line or the cuts changed", () => {
  const order = ["a", "b", "c", "d"];
  assert.equal(releaseScrollTop({ index: 2, order, scrollTop: 0 }, [...order], 300), 0);
  assert.equal(releaseScrollTop({ index: 0, order, scrollTop: 50 }, order, 300), 50);
  assert.equal(releaseScrollTop({ index: null, order, scrollTop: 0 }, order, 300), 300); // no line shown
  assert.equal(releaseScrollTop(null, order, 300), 300);
  assert.equal(releaseScrollTop({ index: 2, order, scrollTop: 0 }, ["a", "b", "c"], 300), 300); // a cut was removed
  assert.equal(releaseScrollTop({ index: 2, order, scrollTop: 0 }, ["b", "a", "c", "d"], 300), 300); // other order
});

test("a release lands at the line under a resting pointer, and at the pointer once it moved on", () => {
  const order = Array.from({ length: 12 }, (_, i) => `c${i}`);
  const left = (col: number) => g.padding + col * (g.cellWidth + g.gap) + 10;
  const y = g.padding + 10; // in the first row, as seen before the grid scrolled by a row
  const line = { index: dropIndex(left(3), y, order.length, g), order, scrollTop: 0 };
  const release = (x: number) => dropIndex(x, y + releaseScrollTop(line, order, g.cellHeight + g.gap), order.length, g);
  assert.equal(release(left(3)), line.index);
  assert.equal(release(left(1)), 1); // the line has not followed the last move yet
});

test("selection: plain, toggle and range clicks", () => {
  const order = ["a", "b", "c", "d", "e"];
  let s = select(EMPTY_SELECTION, order, "b", { toggle: false, range: false });
  assert.deepEqual([...s.ids], ["b"]);
  s = select(s, order, "d", { toggle: false, range: true });
  assert.deepEqual([...s.ids], ["b", "c", "d"]);
  s = select(s, order, "a", { toggle: true, range: false });
  assert.deepEqual([...s.ids].sort(), ["a", "b", "c", "d"]);
  s = select(s, order, "c", { toggle: true, range: false });
  assert.deepEqual([...s.ids].sort(), ["a", "b", "d"]);
  assert.equal(s.anchor, "c");
});

test("prune and dragged", () => {
  const order = ["a", "b", "c"];
  const s = { ids: new Set(["c", "x"]), anchor: "x" };
  assert.deepEqual(prune(s, order), { ids: new Set(["c"]), anchor: null });
  assert.deepEqual(dragged(order, { ids: new Set(["c", "a"]), anchor: "a" }, "c"), ["a", "c"]);
  assert.deepEqual(dragged(order, { ids: new Set(["c"]), anchor: "c" }, "b"), ["b"]);
});

test("thumbDeviceWidth avoids fractional-DPR rounding cliffs", () => {
  assert.equal(thumbDeviceWidth(205, 1.25), 256);
  assert.equal(thumbDeviceWidth(260, 1.25), 512);
  assert.equal(thumbDeviceWidth(115, 1.25), 128);
});

const ORDER = ["a", "b", "c", "d", "e", "f", "g", "h"];

test("keyboardMoveIndex moves one cut one place, as a drop beside its neighbour would", () => {
  // Right: "b" goes after "c" — the drop index after "c" is 3.
  assert.equal(keyboardMoveIndex(ORDER, ["b"], 1), 3);
  assert.deepEqual(moved(ORDER, ["b"], 3), ["a", "c", "b", "d", "e", "f", "g", "h"]);
  // Left: "c" goes before "b".
  assert.equal(keyboardMoveIndex(ORDER, ["c"], -1), 1);
  assert.deepEqual(moved(ORDER, ["c"], 1), ["a", "c", "b", "d", "e", "f", "g", "h"]);
  // A row of 4 columns.
  assert.deepEqual(moved(ORDER, ["b"], keyboardMoveIndex(ORDER, ["b"], 4)!), ["a", "c", "d", "e", "f", "b", "g", "h"]);
  assert.deepEqual(moved(ORDER, ["f"], keyboardMoveIndex(ORDER, ["f"], -4)!), ["a", "f", "b", "c", "d", "e", "g", "h"]);
});

test("keyboardMoveIndex clamps to the ends and reports no change there", () => {
  assert.equal(keyboardMoveIndex(ORDER, ["a"], -1), null);
  assert.equal(keyboardMoveIndex(ORDER, ["h"], 1), null);
  assert.equal(keyboardMoveIndex(ORDER, ["g"], 4), ORDER.length);
  assert.deepEqual(moved(ORDER, ["c"], keyboardMoveIndex(ORDER, ["c"], -ORDER.length)!)[0], "c");
  assert.deepEqual(moved(ORDER, ["c"], keyboardMoveIndex(ORDER, ["c"], ORDER.length)!).at(-1), "c");
  assert.equal(keyboardMoveIndex(ORDER, [], 1), null);
  assert.equal(keyboardMoveIndex(ORDER, ["b"], 0), null);
});

test("keyboardMoveIndex moves a selection as one block in cut order", () => {
  // Contiguous: b, c, d one place right → after "e".
  assert.deepEqual(moved(ORDER, ["b", "c", "d"], keyboardMoveIndex(ORDER, ["b", "c", "d"], 1)!), ["a", "e", "b", "c", "d", "f", "g", "h"]);
  assert.deepEqual(moved(ORDER, ["b", "c", "d"], keyboardMoveIndex(ORDER, ["b", "c", "d"], -1)!), ["b", "c", "d", "a", "e", "f", "g", "h"]);
  assert.equal(keyboardMoveIndex(ORDER, ["a", "b"], -1), null);
  // Scattered: the block gathers with its first cut one place earlier (left) or its last cut one later (right).
  assert.deepEqual(moved(ORDER, ["c", "f"], keyboardMoveIndex(ORDER, ["c", "f"], -1)!), ["a", "c", "f", "b", "d", "e", "g", "h"]);
  assert.deepEqual(moved(ORDER, ["c", "f"], keyboardMoveIndex(ORDER, ["c", "f"], 1)!), ["a", "b", "d", "e", "g", "c", "f", "h"]);
  // A scattered selection at the start still gathers.
  assert.deepEqual(moved(ORDER, ["a", "c"], keyboardMoveIndex(ORDER, ["a", "c"], -1)!), ["a", "c", "b", "d", "e", "f", "g", "h"]);
});

test("navigate and moveStep map keys to grid positions", () => {
  assert.equal(navigate("ArrowRight", 2, 10, 4), 3);
  assert.equal(navigate("ArrowLeft", 0, 10, 4), 0);
  assert.equal(navigate("ArrowDown", 7, 10, 4), 9);
  assert.equal(navigate("ArrowUp", 2, 10, 4), 0);
  assert.equal(navigate("Home", 5, 10, 4), 0);
  assert.equal(navigate("End", 5, 10, 4), 9);
  assert.equal(navigate("a", 5, 10, 4), null);
  assert.equal(navigate("ArrowRight", 0, 0, 4), null);
  assert.equal(moveStep("ArrowUp", 10, 4), -4);
  assert.equal(moveStep("ArrowRight", 10, 4), 1);
  assert.equal(moveStep("End", 10, 4), 10);
  assert.equal(moveStep("Enter", 10, 4), null);
});

test("moveAnnouncement says where the moved cuts are now", () => {
  const name = (id: string) => `Cut ${id}`;
  assert.equal(moveAnnouncement(["a", "c", "b"], ["b"], name), "Moved Cut b to position 3 of 3.");
  assert.equal(moveAnnouncement(["c", "a", "b", "d"], ["a", "b"], name), "Moved 2 cuts to positions 2–3 of 4.");
});
