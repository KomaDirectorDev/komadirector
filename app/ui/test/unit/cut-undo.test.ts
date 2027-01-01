import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { type CutStep, disabledEditItems, doneText, editShortcut, removalToNotice, removedText, useCutUndoState } from "../../src/workspaces/arrange/cutUndo.ts";

const step = (over: Partial<CutStep> = {}): CutStep => ({ step: "s1", kind: "remove", cuts: ["c001", "c002"], blocked: null, ...over });
const project = (undo: CutStep | null, redo: CutStep | null = null) => ({ opening: "o", revision: 1, undo, redo });

describe("editShortcut", () => {
  const key = (over: object) => ({ key: "z", code: "KeyZ", ctrlKey: true, metaKey: false, altKey: false, shiftKey: false, ...over });

  test("Mod+Z undoes; Mod+Shift+Z and Mod+Y redo", () => {
    assert.equal(editShortcut(key({})), "undo");
    assert.equal(editShortcut(key({ ctrlKey: false, metaKey: true })), "undo");
    assert.equal(editShortcut(key({ key: "Z", shiftKey: true })), "redo");
    assert.equal(editShortcut(key({ key: "y", code: "KeyY" })), "redo");
  });

  test("no modifier, AltGr and other keys are not taken", () => {
    assert.equal(editShortcut(key({ ctrlKey: false })), null);
    assert.equal(editShortcut(key({ altKey: true })), null);
    assert.equal(editShortcut(key({ key: "Y", code: "KeyY", shiftKey: true })), null);
    assert.equal(editShortcut(key({ key: "a", code: "KeyA" })), null);
  });

  test("a German layout goes by its letters, a Korean one and an IME by the place of the key", () => {
    assert.equal(editShortcut(key({ key: "z", code: "KeyY" })), "undo");
    assert.equal(editShortcut(key({ key: "y", code: "KeyZ" })), "redo");
    assert.equal(editShortcut(key({ key: "\u314b" })), "undo");
    assert.equal(editShortcut(key({ key: "Process", code: "KeyY" })), "redo");
  });
});

describe("the Edit menu", () => {
  test("both are on in a text field, whatever is shown", () => {
    assert.deepEqual(disabledEditItems({ inText: true, gridShown: false, project: null }), []);
  });

  test("in the Grid each is on when its step can run", () => {
    const shown = { inText: false, gridShown: true };
    assert.deepEqual(disabledEditItems({ ...shown, project: project(step()) }), ["edit.redo"]);
    assert.deepEqual(disabledEditItems({ ...shown, project: project(null, step()) }), ["edit.undo"]);
    assert.deepEqual(disabledEditItems({ ...shown, project: project(step(), step()) }), []);
    assert.deepEqual(disabledEditItems({ ...shown, project: project(step({ blocked: "no" }), step({ blocked: "no" })) }), ["edit.undo", "edit.redo"]);
    assert.deepEqual(disabledEditItems({ ...shown, project: undefined }), ["edit.undo", "edit.redo"]);
  });

  test("outside the Grid both are off", () => {
    assert.deepEqual(disabledEditItems({ inText: false, gridShown: false, project: project(step(), step()) }), ["edit.undo", "edit.redo"]);
  });
});

test("the notice is for the newest step, when it is a removal that can be undone and was not dismissed", () => {
  const removal = step();
  assert.equal(removalToNotice(project(removal), new Set()), removal);
  assert.equal(removalToNotice(project(null), new Set()), null);
  assert.equal(removalToNotice(project(step({ kind: "order" })), new Set()), null);
  assert.equal(removalToNotice(project(step({ blocked: "cuts were added" })), new Set()), null);
  useCutUndoState.getState().dismiss("s1");
  assert.equal(removalToNotice(project(removal), useCutUndoState.getState().dismissed), null);
  assert.equal(removalToNotice(project(step({ step: "s2" })), useCutUndoState.getState().dismissed)?.step, "s2");
});

test("the texts count the cuts", () => {
  assert.equal(removedText(step()), "Removed 2 cuts");
  assert.equal(removedText(step({ cuts: ["c001"] })), "Removed 1 cut");
  assert.equal(doneText("undo", step()), "Undone: 2 cuts are back.");
  assert.equal(doneText("redo", step({ cuts: ["c001"] })), "Done again: 1 cut is removed.");
  assert.equal(doneText("undo", step({ kind: "order", cuts: [] })), "Undone: the cuts are in their order from before.");
  assert.equal(doneText("redo", step({ kind: "order", cuts: [] })), "Done again: the new order of the cuts.");
});
