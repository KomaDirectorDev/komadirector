import assert from "node:assert/strict";
import { test } from "node:test";
import { type FieldDraft, draftSaved, isUnsaved, stillToSave, typedValue } from "../../src/state/fieldDraft.ts";

const at = (revision: number, opening = "a") => ({ opening, revision });

test("a typed value is shown and unsaved until the core saved it", () => {
  const draft: FieldDraft<string> = { value: "typed" };
  assert.equal(isUnsaved(draft), true);
  assert.equal(typedValue(draft, at(9)), "typed");
  assert.equal(isUnsaved(undefined), false);
  assert.equal(typedValue(undefined, at(9)), undefined);
});

test("a saved value is shown until the project on screen has it, then the project's is", () => {
  const draft = draftSaved({ value: "typed" }, "typed", at(5));
  assert.equal(isUnsaved(draft), false);
  assert.equal(typedValue(draft, at(4)), "typed", "the answer is not drawn yet");
  assert.equal(typedValue(draft, at(5)), undefined);
  assert.equal(typedValue(draft, at(6)), undefined, "a newer version may hold another writer's value");
  assert.equal(typedValue(draft, at(1, "b")), undefined, "another opening counts its own revisions");
});

test("an answer for an older text leaves what was typed since unsaved", () => {
  const typedOn: FieldDraft<string> = { value: "typed on" };
  assert.equal(draftSaved(typedOn, "typed", at(5)), typedOn);
  assert.equal(draftSaved(undefined, "typed", at(5)), undefined);
});

test("the same value typed again is the value that was saved, and keeps its spelling", () => {
  const same = (a: { text: string }, b: { text: string }) => Number(a.text) === Number(b.text);
  const draft = draftSaved({ value: { text: "33.0" } }, { text: "33" }, at(5), same);
  assert.deepEqual(draft, { value: { text: "33.0" }, saved: at(5) });
  const other: FieldDraft<{ text: string }> = { value: { text: "34" } };
  assert.equal(draftSaved(other, { text: "33" }, at(5), same), other);
});

test("a late answer does not move a saved draft back to an older version", () => {
  const draft = draftSaved({ value: "typed" }, "typed", at(7));
  assert.equal(draftSaved(draft, "typed", at(5)), draft);
});

test("a queued save is sent only while the draft still holds that same unsaved value (point 26)", () => {
  assert.equal(stillToSave({ value: "newer" }, "newer"), true, "ordinary unsaved text is still sent");
  assert.equal(stillToSave(draftSaved({ value: "newer" }, "newer", at(5)), "newer"), false, "already saved");
  assert.equal(stillToSave({ value: "mine", saved: at(6) }, "newer"), false, "replaced by Put back");
  assert.equal(stillToSave({ value: "newer 2" }, "newer"), false, "replaced by newer typing");
  assert.equal(stillToSave(undefined, "newer"), false, "draft cleared");
});
