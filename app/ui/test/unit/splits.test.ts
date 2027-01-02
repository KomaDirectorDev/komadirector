import { CoreError } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  type DraftSplit,
  type EditedSplits,
  type SentSplits,
  SPLITS_CONFLICT,
  SPLITS_CONFLICT_MESSAGE,
  SPLITS_CUTS_CONFLICT,
  SPLITS_JOB,
  applyEnded,
  applyErrorMessage,
  applyFailed,
  applyThrownError,
  editedAfterApply,
  holdsSent,
  keptOver,
  savedAfterAll,
  shownSplits,
  type Polygon,
  clampPoint,
  cutsWithAttachedWork,
  defaultNewBox,
  edgeMidpoints,
  insertVertex,
  mergePolygons,
  moveSplitOrder,
  moveVertex,
  polygonBounds,
  polygonCentroid,
  polygonsEqual,
  removeVertex,
  splitPolygon,
  translatePolygon,
} from "../../src/workspaces/arrange/splits.ts";

describe("split polygon geometry helpers", () => {
  const rect: Polygon = [
    [100, 100],
    [300, 100],
    [300, 300],
    [100, 300],
  ];

  test("clampPoint and moveVertex keep vertices inside page bounds", () => {
    assert.deepEqual(clampPoint([-10, 999], 600, 900), [0, 900]);
    const moved = moveVertex(rect, 1, [700, -5], 600, 900);
    assert.deepEqual(moved[1], [600, 0]);
    assert.deepEqual(moved[0], [100, 100]);
  });

  test("insertVertex and removeVertex respect the 3-vertex minimum", () => {
    const withFifth = insertVertex(rect, 0, [200, 90], 600, 900);
    assert.equal(withFifth.length, 5);
    assert.deepEqual(withFifth[1], [200, 90]);

    const back = removeVertex(withFifth, 1);
    assert.deepEqual(back, rect);

    const tri: Polygon = [
      [0, 0],
      [100, 0],
      [50, 100],
    ];
    assert.deepEqual(removeVertex(tri, 0), tri);
  });

  test("translatePolygon shifts all vertices and clamps to page edges", () => {
    const moved = translatePolygon(rect, 500, -200, 600, 900);
    const b = polygonBounds(moved);
    assert.equal(b.maxX, 600);
    assert.equal(b.minX, 400);
    assert.equal(b.minY, 0);
    assert.equal(b.maxY, 200);
  });

  test("splitPolygon splits horizontally and vertically (RTL and LTR)", () => {
    const horiz = splitPolygon(rect, "horizontal");
    assert.ok(horiz);
    assert.equal(polygonBounds(horiz[0]).maxY, 200);
    assert.equal(polygonBounds(horiz[1]).minY, 200);

    const vertRtl = splitPolygon(rect, "vertical", true);
    assert.ok(vertRtl);
    // RTL: right half comes first
    assert.equal(polygonBounds(vertRtl[0]).minX, 200);
    assert.equal(polygonBounds(vertRtl[1]).maxX, 200);

    const vertLtr = splitPolygon(rect, "vertical", false);
    assert.ok(vertLtr);
    assert.equal(polygonBounds(vertLtr[0]).maxX, 200);
    assert.equal(polygonBounds(vertLtr[1]).minX, 200);
  });

  test("mergePolygons produces convex hull covering both polygons", () => {
    const a: Polygon = [
      [10, 10],
      [100, 10],
      [100, 100],
      [10, 100],
    ];
    const b: Polygon = [
      [120, 10],
      [220, 10],
      [220, 100],
      [120, 100],
    ];
    const merged = mergePolygons(a, b);
    const bounds = polygonBounds(merged);
    assert.equal(bounds.minX, 10);
    assert.equal(bounds.maxX, 220);
    assert.equal(bounds.minY, 10);
    assert.equal(bounds.maxY, 100);
    assert.equal(merged.length, 4);
  });

  test("midpoints, centroid, reorder, defaultNewBox, and polygonsEqual", () => {
    assert.deepEqual(polygonCentroid(rect), [200, 200]);
    assert.deepEqual(edgeMidpoints(rect)[0], [200, 100]);
    assert.deepEqual(moveSplitOrder(["a", "b", "c"], 0, 1), ["b", "a", "c"]);
    assert.deepEqual(moveSplitOrder(["a", "b", "c"], 0, -1), ["a", "b", "c"]);
    assert.equal(polygonsEqual([rect], [rect]), true);
    assert.equal(polygonsEqual([rect], [moveVertex(rect, 0, [101, 100], 600, 900)]), false);
    const box = defaultNewBox(600, 900, 0);
    assert.equal(box.length, 4);
    assert.ok(polygonBounds(box).width >= 20);
  });

  test("cutsWithAttachedWork detects removed cuts referenced by gaps, keys, or timeline", () => {
    const refs = {
      gaps: [{ after: "c001", before: "c002" }],
      keys: [{ kind: "cut", source: "c003" }, { kind: "output", source: "runs/r1/out.png" }],
      timeline: [{ ref: "c004" }],
    };
    assert.deepEqual(cutsWithAttachedWork(["c005"], refs), []);
    assert.deepEqual(cutsWithAttachedWork(["c001", "c003", "c004", "c005"], refs).sort(), ["c001", "c003", "c004"]);
  });
});

test("editedAfterApply: edits made after Apply get the cuts made for what was sent", () => {
  const polygon: [number, number][] = [[0, 0], [1, 0], [1, 1]];
  const later = [
    { polygon, cutId: "c1", sent: 0 },
    { polygon, cutId: null, sent: 1 }, // the core made c7 for it
    { polygon, cutId: null }, // added since
    { polygon, cutId: "gone" }, // reverted to a cut the Apply removed
  ];
  assert.deepEqual(editedAfterApply(later, ["c1", "c7"]).map((d) => d.cutId), ["c1", "c7", null, null]);
});

test("holdsSent: tells the version an Apply made from another with as many splits", () => {
  const at = (x: number, cutId: string | null) => ({ polygon: [[x, 0], [x + 1, 0], [x, 1]] as [number, number][], cutId });
  const sent = [at(0, "c1"), at(5, null)];
  assert.equal(holdsSent([at(0, "c1"), at(5, "c7")], sent), true);
  assert.equal(holdsSent([at(0, "c1"), at(6, "c7")], sent), false, "another polygon");
  assert.equal(holdsSent([at(0, "c2"), at(5, "c7")], sent), false, "another cut");
  assert.equal(holdsSent([at(0, "c1")], sent), false);
});

describe("shownSplits: splits edited while the saved ones change", () => {
  const at = (x: number, cutId: string | null): DraftSplit => ({ polygon: [[x, 0], [x + 1, 0], [x, 1]], cutId });
  const before = [at(0, "c1")];
  const mine = [at(0, "c1"), at(5, null)];
  const others = [at(7, "c8"), at(9, "c9")];
  const edited: EditedSplits = { page: "p1", key: "v1", on: before, items: mine };

  test("the edits stay and the user is asked, until the page holds what they were made on again", () => {
    assert.deepEqual(shownSplits(edited, null, "p1", "v1", before), { items: mine, savedChanged: false });
    assert.deepEqual(shownSplits(edited, null, "p1", "v2", others), { items: mine, savedChanged: true });
    assert.deepEqual(shownSplits(edited, null, "p1", "v3", [at(1, "c10")]), { items: mine, savedChanged: true }, "changed once more");
  });

  test("with nothing edited, the saved ones show without a question", () => {
    assert.deepEqual(shownSplits(null, null, "p1", "v2", others), { items: others, savedChanged: false });
    assert.deepEqual(shownSplits({ ...edited, items: [at(0, "c1")] }, null, "p1", "v2", others), { items: others, savedChanged: false }, "edited back");
    const same = [at(0, "c4"), at(5, "c5")];
    assert.deepEqual(shownSplits(edited, null, "p1", "v2", same), { items: same, savedChanged: false }, "saved as they were edited");
    assert.deepEqual(shownSplits(edited, null, "p2", "v2", others), { items: others, savedChanged: false }, "another page");
  });

  test("the version an Apply made asks nothing; another one does, for what was edited on after Apply", () => {
    const sent: SentSplits = { page: "p1", key: "v1", on: before, items: mine.map((s, i) => ({ ...s, sent: i })), answer: "v2" };
    const applied = [at(0, "c1"), at(5, "c2")];
    assert.deepEqual(shownSplits(sent, sent, "p1", "v2", applied), { items: applied, savedChanged: false });
    const on: EditedSplits = { page: "p1", key: "v1", on: before, items: [...sent.items, at(20, null)] };
    const shown = shownSplits(on, sent, "p1", "v2", applied);
    assert.equal(shown.savedChanged, false);
    assert.deepEqual(shown.items.map((s) => s.cutId), ["c1", "c2", null]);
    assert.deepEqual(shownSplits(on, { ...sent, answer: null }, "p1", "v2", applied), shown, "the event came before the answer");
    assert.deepEqual(shownSplits(on, sent, "p1", "v3", others), { items: on.items, savedChanged: true });
  });

  test("splits sent stay on screen while the core has not answered, also when another version shows meanwhile", () => {
    // Sent on v1; the late answer of an earlier Apply, which was left, shows v2 first.
    const sent: SentSplits = { page: "p1", key: "v1", on: before, items: mine.map((s, i) => ({ ...s, sent: i })), answer: null };
    assert.deepEqual(shownSplits(sent, sent, "p1", "v2", others), { items: sent.items, savedChanged: true });
    const applied = [at(0, "c1"), at(5, "c2")];
    assert.deepEqual(shownSplits(sent, sent, "p1", "v2", applied), { items: applied, savedChanged: false }, "the version it made");
    assert.deepEqual(shownSplits(sent, { ...sent, answer: "v3" }, "p1", "v2", others), { items: others, savedChanged: false }, "saved: nothing to choose");
  });

  test("applyFailed: an answer that refuses ends an Apply; a lost one leaves open whether the core has it", () => {
    const sent: SentSplits = { page: "p1", key: "v1", on: before, items: mine.map((s, i) => ({ ...s, sent: i })), answer: null };
    assert.equal(applyFailed(sent, new CoreError("PageError", "no such cut", 400)), null);
    for (const error of [new CoreError("NetworkError", "gone", 0), new CoreError("ProjectWriteError", "disk", 500), new Error("odd")]) {
      assert.deepEqual(applyFailed(sent, error), { ...sent, lost: true });
    }
    // Edited on after the lost answer: the version that has what was sent asks nothing, and the edits keep its cuts.
    const on: EditedSplits = { page: "p1", key: "v1", on: before, items: [...sent.items, at(20, null)] };
    const shown = shownSplits(on, { ...sent, lost: true }, "p1", "v2", [at(0, "c1"), at(5, "c2")]);
    assert.deepEqual(shown, { items: [at(0, "c1"), at(5, "c2"), at(20, null)], savedChanged: false });
    assert.equal(shownSplits(on, { ...sent, lost: true }, "p1", "v2", others).savedChanged, true, "another version asks");
  });

  test("an Apply answered while an earlier one's version shows goes on: its own version asks nothing and keeps the cuts", () => {
    // Sent on v1 and edited on; the earlier Apply made v2, and the answer names v3 before the page shows it.
    const sent: SentSplits = { page: "p1", key: "v1", on: before, items: mine.map((s, i) => ({ ...s, sent: i })), answer: "v3" };
    const on: EditedSplits = { page: "p1", key: "v1", on: before, items: [...sent.items, at(20, null)] };
    const early = shownSplits(on, sent, "p1", "v2", others);
    assert.equal(early.savedChanged, true);
    assert.equal(applyEnded(sent, "v2", early.savedChanged), false);
    const own = shownSplits(on, sent, "p1", "v3", [at(0, "c1"), at(5, "c2")]);
    assert.deepEqual(own, { items: [at(0, "c1"), at(5, "c2"), at(20, null)], savedChanged: false });
    assert.equal(applyEnded(sent, "v3", own.savedChanged), true);
    assert.equal(applyEnded(sent, "v2", false), true, "nothing edited on: a later version shows already");
    assert.equal(applyEnded(sent, "v1", false), false, "not shown yet");
    assert.equal(applyEnded({ ...sent, answer: null }, "v2", false), false, "not answered yet");
    assert.equal(applyEnded({ ...sent, answer: null, lost: true }, "v2", true), true, "no answer will name a version");
  });

  test("savedAfterAll: only a lost Apply whose splits are saved takes its error away", () => {
    const sent: SentSplits = { page: "p1", key: "v1", on: before, items: mine, answer: null };
    const applied = [at(0, "c1"), at(5, "c2")];
    assert.equal(savedAfterAll({ ...sent, lost: true }, applied), true);
    assert.equal(savedAfterAll({ ...sent, lost: true }, others), false);
    assert.equal(savedAfterAll(sent, applied), false);
  });

  test("keptOver: a split keeps its cut only while the page has it", () => {
    const items = [{ ...at(0, "c1"), sent: 0 }, at(5, null), at(7, "c8")];
    assert.deepEqual(keptOver(items, others), [at(0, null), at(5, null), at(7, "c8")]);
  });

  test("applyErrorMessage and 409 SplitsConflictError keep the user's edits with a plain sentence", () => {
    const conflict = new CoreError(SPLITS_CONFLICT, "the saved splits of this page changed meanwhile; nothing was saved", 409);
    assert.equal(applyErrorMessage(conflict), SPLITS_CONFLICT_MESSAGE);
    assert.equal(applyErrorMessage(new CoreError("PageError", "bad polygon", 400)), "bad polygon");
    assert.equal(applyErrorMessage("raw text"), "raw text");

    const wrapped = applyThrownError(conflict);
    assert.ok(wrapped instanceof Error && !(wrapped instanceof CoreError));
    assert.equal(wrapped.message, SPLITS_CONFLICT_MESSAGE);
    assert.equal(wrapped.cause, conflict);
    const other409 = new CoreError("ProjectChangedError", "the open project changed", 409);
    assert.equal(applyThrownError(other409), other409, "other errors are thrown unchanged so Save sees their CoreError status");

    const sent: SentSplits = { page: "p1", key: "v1", on: before, items: mine.map((s, i) => ({ ...s, sent: i })), answer: null };
    assert.equal(applyFailed(sent, conflict), null, "409 ends the Apply so the edits stay as drafts");
    assert.deepEqual(shownSplits(sent, null, "p1", "v2", others), { items: sent.items, savedChanged: true });
    const editedFurther: EditedSplits = { page: "p1", key: "v1", on: before, items: [...sent.items, at(20, null)] };
    assert.deepEqual(shownSplits(editedFurther, null, "p1", "v2", others), { items: editedFurther.items, savedChanged: true });
  });

  test("an Apply refused for a job, or for work or an order it does not know, says so and keeps the edits", () => {
    const sent: SentSplits = { page: "p1", key: "v1", on: before, items: mine, answer: null };
    for (const [type, message] of [
      [SPLITS_JOB, "The splits were not applied because a job for a cut or gap they remove has not finished. Wait for it, resume the queue if it is paused, or cancel it, then apply them again."],
      [SPLITS_CUTS_CONFLICT, "The splits were not applied because work on a cut they remove, or the order of the cuts, changed first."],
    ] as const) {
      const refused = new CoreError(type, "the core's words", 409);
      assert.equal(applyErrorMessage(refused), message);
      const thrown = applyThrownError(refused);
      assert.ok(thrown instanceof Error && !(thrown instanceof CoreError));
      assert.deepEqual([thrown.message, thrown.cause], [message, refused]);
      assert.equal(applyFailed(sent, refused), null);
    }
  });
});
