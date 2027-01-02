// The changed fields of an intent over what the project holds.
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  type IntentEdit, askedFields, fieldsToSave, intentClicked, intentNotSaved, intentQueued, intentRefused, intentReleased, intentRequest, intentSaved, intentSent, intentTurn, keepField,
  liveIntent, ownSince, savedAsSame,
  savedFieldText, shownIntent, takeSavedField, typeIntent, unsavedFields, withEdit, withOwnSave,
} from "../../src/workspaces/fill/intentEdits.ts";
import type { Gap, GapPositions, IntentDraft } from "../../src/workspaces/fill/model.ts";

const positions = { keys: [{ id: "k0001", frameInGap: 6 }], start: 0, end: 12, span: 12, fps: 24 } as unknown as GapPositions;
const step = (text: string, at = 0.5, keyId: string | null = null) => ({ text, at, keyId });
const saved: IntentDraft = { description: "she waits", camera: "", keep: "hat", avoid: "", steps: [step("turns")] };
const type = (patch: Partial<IntentDraft>, on = saved, edit: IntentEdit = {}) => typeIntent(edit, on, patch);
const live = (edit: IntentEdit, now: Partial<IntentDraft> = {}) => liveIntent(edit, { ...saved, ...now }, positions);

test("a field the user did not change shows the new saved value and is not saved", () => {
  const edit = live(type({ camera: "pan left" }), { description: "they leave" });
  assert.deepEqual(askedFields(edit), []);
  const now = { ...saved, description: "they leave" };
  assert.deepEqual(shownIntent(now, edit), { ...now, camera: "pan left" });
  assert.deepEqual(fieldsToSave(edit, now, {}, positions), { values: { camera: "pan left" }, left: [] });
  assert.deepEqual(shownIntent(saved, undefined), saved);
});

test("a field changed on both sides stays, waits for the user and is not written until then", () => {
  const now = { ...saved, description: "they leave" };
  let edit = live(type({ description: "she runs", camera: "pan left" }), now);
  assert.deepEqual(askedFields(edit), ["description"]);
  assert.equal(shownIntent(now, edit).description, "she runs");
  assert.equal(live(edit, now), edit, "asked once");
  assert.deepEqual(fieldsToSave(edit, now, {}, positions), { values: { camera: "pan left" }, left: ["description"] });
  // Also before the page has drawn, and so marked, the new value.
  assert.deepEqual(fieldsToSave(type({ description: "she runs" }), now, {}, positions), { values: {}, left: ["description"] });

  edit = live(type({ description: "she waits" }, now, edit), now);
  assert.deepEqual(askedFields(edit), ["description"], "typing past the old value answers nothing");
  const kept = live(keepField(edit, "description", now), now);
  assert.deepEqual(askedFields(kept), []);
  assert.deepEqual(fieldsToSave(kept, now, {}, positions).values, { description: "she waits", camera: "pan left" });
  assert.deepEqual(askedFields(live(kept, { description: "they run" })), ["description"], "another change asks again");
  assert.equal(shownIntent(now, takeSavedField(edit, "description")).description, "they leave");
  assert.deepEqual(keepField({}, "camera", now), {});
});

test("nothing is asked once the project holds what was typed, or again what it was typed over", () => {
  assert.deepEqual(live(type({ description: "they leave " }), { description: "they leave" }), {}, "spaces at the end are not saved");
  assert.deepEqual(live(type({ keep: "hat\n\ncoat" }), { keep: "hat\ncoat" }), {});
  const asked = live(type({ description: "she runs" }), { description: "they leave" });
  const back = live(asked);
  assert.deepEqual(askedFields(back), []);
  assert.equal(shownIntent(saved, back).description, "she runs");
  assert.deepEqual(live(type({ description: "she waits" })), {}, "typed back");
  const spaced = type({ description: "she waits " });
  assert.equal(live(spaced), spaced, "a space being typed stays");
});

test("the steps are one field, and a linked step is the same wherever its key is", () => {
  const mine = [...saved.steps, step("smiles")];
  const asked = live(type({ steps: mine }), { steps: [step("sits")] });
  assert.deepEqual(askedFields(asked), ["steps"]);
  assert.deepEqual(shownIntent({ ...saved, steps: [step("sits")] }, asked).steps, mine, "not merged");
  assert.ok(savedAsSame("steps", [step("sits", 0.2, "k0001")], [step("sits", 0.5, "k0001")], positions));
  assert.ok(!savedAsSame("steps", [step("sits", 0.2)], [step("sits", 0.5)], positions));
});

test("the user's own save never brings the question, whichever comes first: its event or its answer", () => {
  const sent = intentSent(type({ description: "rain" }), saved, { description: "rain" });
  assert.deepEqual(live(sent, { description: "rain" }), {}, "the event shows it");
  const on = type({ description: "rain and wind" }, saved, sent);
  assert.equal(live(on, { description: "other" }), on, "nothing is asked before the answer");
  for (const after of [live(on, { description: "rain" }), live(intentSaved(on, { description: "rain" }, 1), { description: "rain" })]) {
    assert.deepEqual(askedFields(after), []);
    assert.equal(after.description?.value, "rain and wind");
    assert.deepEqual(fieldsToSave(after, { ...saved, description: "rain" }, {}, positions).left, []);
    assert.deepEqual(askedFields(live(after, { description: "they leave" })), ["description"], "a later change from elsewhere does");
  }
  assert.deepEqual(live(intentSaved(sent, { description: "rain" }, 1), { description: "rain" }), {});
});

test("what was typed since a save went out is a change of what that save wrote", () => {
  const on = type({ description: "rain and wind" }, saved, intentSent(type({ description: "rain" }), saved, { description: "rain" }));
  assert.deepEqual(intentSaved(on, { description: "rain" }, 1), { description: { value: "rain and wind", on: "rain" } });
});

test("a field put back to the saved value before the save of the click goes out stays as the user left it", () => {
  const undone = live(type({ description: "she waits" }, saved, type({ description: "mine" })));
  assert.deepEqual(undone, {}, "it is no change until then");
  const sent = live(intentSent(undone, saved, { description: "mine" }));
  const now = { ...saved, description: "mine" };
  for (const after of [live(sent, now), live(intentSaved(sent, { description: "mine" }, 1), now)]) {
    assert.equal(shownIntent(now, after).description, "she waits");
    assert.deepEqual(askedFields(after), []);
    assert.deepEqual(fieldsToSave(after, now, {}, positions).values, { description: "she waits" });
  }
  assert.deepEqual(live(intentNotSaved(sent, { description: "mine" })), {}, "a failed save leaves nothing to save");
});

test("a failed save keeps the changes; one that reached the core all the same asks nothing", () => {
  const failed = intentNotSaved(intentSent(type({ description: "rain" }), saved, { description: "rain" }), { description: "rain" });
  assert.equal(live(failed), failed);
  const on = type({ description: "rain and wind" }, saved, failed);
  assert.deepEqual(live(on, { description: "rain" }), { description: { value: "rain and wind", on: "rain" } });
  assert.deepEqual(askedFields(live(on, { description: "they leave" })), ["description"]);
});

test("a save after another one of the user may go over what that one wrote", () => {
  const edit = type({ description: "rain and wind" }); // typed before the answer of the save of "rain"
  const now = { ...saved, description: "rain" };
  assert.deepEqual(fieldsToSave(edit, now, now, positions).left, []);
  assert.deepEqual(fieldsToSave(edit, { ...saved, description: "they leave" }, now, positions).left, ["description"]);
});

test("only what the user's saves sent since the click counts as their own", () => {
  const first = withOwnSave({}, { description: "rain" }, 1);
  const own = withOwnSave(first, { camera: "pan" }, 2);
  assert.deepEqual(ownSince(own, 0), { description: "rain", camera: "pan" }, "a later save of another field does not hide an earlier one");
  assert.deepEqual(ownSince(own, 1), { camera: "pan" });
  assert.deepEqual(ownSince(own, 2), {});
  // The assistant saved the Keep list, and the camera was saved over that: the Keep list still waits for the user.
  const edit = type({ keep: "coat", camera: "tilt" });
  const now = { ...saved, keep: "gloves", camera: "pan" };
  assert.deepEqual(fieldsToSave(edit, now, ownSince(own, 1), positions), { values: { camera: "tilt" }, left: ["keep"] });
});

test("the request has only the changed fields, each with what the page read for it, exactly as saved", () => {
  const steps = [{ at: 0.2, text: "a" }, { at: 0.3, text: "b " }];
  const gap = {
    after: "c1", before: "c2", children: [], intentKeyIds: ["k0001", "gone"],
    intent: { description: "they leave ", camera: "", keep: ["hat"], avoid: [], steps },
  } as unknown as Gap;
  assert.deepEqual(intentRequest(gap, { camera: " pan " }, positions), { changes: { camera: "pan" }, was: { camera: "" } });
  assert.deepEqual(intentRequest(gap, { description: "", keep: "hat\n coat\n" }, positions),
    { changes: { description: "", keep: ["hat", "coat"] }, was: { description: "they leave ", keep: ["hat"] } });
  assert.deepEqual(intentRequest(gap, { steps: [step("sits", 0.2, "k0001")] }, positions),
    { changes: { steps: [{ at: 0.5, text: "sits" }], keyIds: ["k0001"] }, was: { steps, keyIds: ["k0001", "gone"] } });
  assert.deepEqual(intentRequest(null, { description: "rain", steps: [] }, positions),
    { changes: { description: "rain", steps: [], keyIds: [] }, was: { description: "", steps: [], keyIds: [] } });
});

test("a save the core refused leaves the changes as they were, and the new saved value brings the question", () => {
  const values = { description: "she runs", camera: "pan" };
  const now = { ...saved, description: "they leave" };
  const refused = intentRefused(live(intentSent(type(values), saved, values), now), values, positions);
  assert.deepEqual(refused, type(values));
  const asked = live(refused, now);
  assert.deepEqual(askedFields(asked), ["description"]);
  assert.equal(shownIntent(now, asked).description, "she runs");
  assert.deepEqual(fieldsToSave(type(values), now, {}, positions), { values: { camera: "pan" }, left: ["description"] });
  // Typed on while the save was under way, and a field that was not part of it.
  const on = type({ description: "she runs on", keep: "coat" }, saved, intentSent(type(values), saved, values));
  assert.deepEqual(intentRefused(on, values, positions), type({ ...values, description: "she runs on", keep: "coat" }));
  // Put back to the saved value since the click: no change, so nothing is asked.
  assert.deepEqual(live(intentRefused(intentSent({}, saved, { description: "she runs" }), { description: "she runs" }, positions)), {});
});

test("a refused save still knows what an earlier one without an answer had sent", () => {
  const rain = { description: "rain" }, wind = { description: "rain and wind" };
  const lost = intentNotSaved(intentSent(type(rain), saved, rain), rain);
  const edit = type(wind, saved, lost);
  // The page has not read "rain" yet, so the core refuses this one.
  const refused = intentRefused(intentSent(edit, saved, wind), wind, positions);
  assert.deepEqual(refused, edit);
  const now = { ...saved, ...rain };
  assert.deepEqual(askedFields(live(refused, now)), []);
  assert.deepEqual(fieldsToSave(edit, now, {}, positions), { values: wind, left: [] }, "sent again over the user's own");
  assert.deepEqual(intentNotSaved(intentSent(edit, saved, wind), wind).description?.sent, { value: "rain and wind", over: true });
});

test("a gap without changes is left out, and the saved value is told in one line", () => {
  const edit = type({ camera: "pan" });
  assert.deepEqual(withEdit({ a: edit }, "b", edit), { a: edit, b: edit });
  assert.deepEqual(withEdit({ a: edit, b: edit }, "a", {}), { b: edit });
  assert.equal(savedFieldText("steps", { ...saved, steps: [step("turns"), step("sits", 0.2, "k0001")] }), "turns (50%), sits (k0001)");
  assert.equal(savedFieldText("keep", { ...saved, keep: "hat\ncoat" }), "hat, coat");
  assert.equal(savedFieldText("description", { ...saved, description: "one\ntwo" }), "one two");
  assert.equal(savedFieldText("camera", saved), "empty");
});

test("the text of a saved field stays as it was typed, whichever comes first: the save's event or its answer", () => {
  const typed = { description: "rain and ", keep: "hat\n", steps: [step("turns ")] };
  const now = { description: "rain and", keep: "hat", steps: [step("turns")] };
  const sent = intentSent(type(typed), saved, typed);
  for (const after of [live(sent, now), live(intentSaved(sent, typed, 1), now), live(intentSaved(live(sent, now), typed, 1), now)]) {
    assert.deepEqual(shownIntent({ ...saved, ...now }, after), { ...saved, ...typed });
    assert.deepEqual(unsavedFields(after), {}, "it is no change");
    assert.deepEqual(askedFields(after), []);
    assert.equal(live(after, now), after, "it stays until it is typed on");

    const on = live(typeIntent(after, { ...saved, ...now }, { description: "rain and wind" }), now);
    assert.deepEqual(unsavedFields(on), { description: { value: "rain and wind", on: "rain and " } });
    assert.deepEqual(askedFields(live(on, { ...now, description: "they leave" })), ["description"]);
    assert.deepEqual(live(after, { description: "they leave", keep: "coat", steps: [] }), {}, "a new saved value shows: nothing unsaved is under it");
  }
});

test("a save that goes out over a field kept as typed leaves the text on screen", () => {
  const now = { ...saved, description: "rain and" };
  const stored = live(intentSaved(intentSent(type({ description: "rain and " }), saved, { description: "rain and " }), { description: "rain and " }, 1), now);
  const sent = live(intentSent(stored, now, { description: "mine" }), now);
  const after = live(intentSaved(sent, { description: "mine" }, 1), { description: "mine" });
  assert.equal(shownIntent({ ...saved, description: "mine" }, after).description, "rain and ");
  assert.deepEqual(Object.keys(unsavedFields(after)), ["description"]);
});

test("typing on after a save and back to the text it left is no change again", () => {
  const now = { ...saved, description: "rain and" };
  const stored = live(intentSaved(intentSent(type({ description: "rain and " }), saved, { description: "rain and " }), { description: "rain and " }, 1), now);
  const on = live(type({ description: "rain and w" }, now, stored), now);
  assert.deepEqual(Object.keys(unsavedFields(on)), ["description"]);
  const back = live(type({ description: "rain and " }, now, on), now);
  assert.deepEqual(unsavedFields(back), {});
  assert.equal(shownIntent(now, back).description, "rain and ", "the space stays on screen");
  assert.equal(live(back, now), back);
  assert.deepEqual(live(type({ description: "rain and" }, now, on), now), {}, "typed back to what is stored");

  // A failed save can have reached the core all the same: the text typed back then stays a change over it.
  const failed = intentNotSaved(intentSent(on, now, { description: "rain and w" }), { description: "rain and w" });
  const undone = live(type({ description: "rain and " }, now, failed), now);
  assert.equal(shownIntent(now, live(undone, { description: "rain and w" })).description, "rain and ");
});

test("a field put back while its save waits for its turn stays a change until that save is answered or given up", () => {
  const values = { camera: "pan left" };
  const queued = intentQueued(type(values), saved, values, 2);
  const undone = live(type({ camera: "" }, saved, queued));
  assert.equal(shownIntent(saved, unsavedFields(undone)).camera, "");
  assert.deepEqual(Object.keys(unsavedFields(undone)), ["camera"], "the save will replace what is on screen");
  assert.deepEqual(live(intentTurn(undone, 2)), {}, "nothing is left once that save is given up");
  assert.deepEqual(live(intentQueued({}, saved, values, 2)), intentQueued({}, saved, values, 2), "also when it was put back before the save was asked for");

  const now = { ...saved, ...values };
  const landed = live(intentSaved(intentSent(intentTurn(undone, 2), saved, values), values, 2), now);
  assert.deepEqual(landed, { camera: { value: "", on: "pan left" } });
  assert.deepEqual(fieldsToSave(landed, now, {}, positions).values, { camera: "" });
});

test("a save that waits stays marked while an earlier one of the field is answered", () => {
  const first = { camera: "pan left" };
  const second = { camera: "zoom" };
  const sent = intentSent(type(first), saved, first);
  const queued = intentQueued(type(second, saved, sent), saved, second, 3);
  const undone = type(first, saved, queued); // back to what the first one writes
  const now = { ...saved, ...first };
  assert.deepEqual(live(intentSaved(undone, first, 2), now), { camera: { value: "pan left", on: "pan left", queued: 3 } });
  assert.deepEqual(Object.keys(live(intentNotSaved(undone, first))), ["camera"]);
  assert.deepEqual(live(intentRefused(undone, first, positions)).camera?.queued, 3);
  assert.equal(intentTurn(queued, 2).camera?.queued, 3, "the turn of another save changes nothing");
  assert.deepEqual(intentTurn(queued, 3).camera, sent.camera && { ...sent.camera, value: "zoom" });
  assert.equal(keepField(queued, "camera", now).camera?.queued, 3);
});

test("a field put back while Generate waits stays a change until its save is over, or the action ends without one", () => {
  const values = { camera: "pan left" };
  const clicked = intentClicked(type(values), saved, values, 1);
  assert.equal(live(clicked), clicked, "the mark alone changes nothing on screen");
  const undone = live(type({ camera: "" }, saved, clicked));
  assert.deepEqual(Object.keys(unsavedFields(undone)), ["camera"], "the save will replace what is on screen");
  assert.equal(shownIntent(saved, undone).camera, "");
  assert.equal(live(undone), undone, "and it stays so with every drawing");
  assert.deepEqual(live(intentReleased(undone, 1)), {}, "nothing is left of an action that saves nothing");
  assert.deepEqual(live(intentReleased(clicked, 1)), type(values), "a text that was not put back stays");

  const queued = live(intentQueued(undone, saved, values, 1));
  assert.deepEqual(queued.camera, { value: "", on: "", queued: 1 }, "the save has the mark from then on");
  const landed = live(intentSaved(intentSent(intentTurn(queued, 1), saved, values), values, 1), { ...saved, ...values });
  assert.deepEqual(landed, { camera: { value: "", on: "pan left" } });
});

test("an action that ends without a save takes back only its own mark", () => {
  const values = { camera: "pan left" };
  const both = intentClicked(type({ camera: "" }, saved, intentClicked(type(values), saved, values, 1)), saved, { camera: "" }, 2);
  assert.deepEqual(Object.keys(unsavedFields(live(intentReleased(both, 2)))), ["camera"]);
  assert.deepEqual(Object.keys(unsavedFields(live(intentReleased(both, 1)))), ["camera"]);
  assert.deepEqual(live(intentReleased(intentReleased(both, 1), 2)), {});
  assert.deepEqual(intentClicked(both, saved, { camera: "" }, 2), both, "marked once for each click");
});

test("a save takes the marks of older clicks away: they write nothing over it; a newer one stays", () => {
  const values = { description: "rain ", camera: "pan left" };
  const clicked = intentClicked(type(values), saved, values, 1);
  const put = live(type({ camera: "" }, saved, clicked));
  const now = { ...saved, description: "rain" };
  const after = live(intentSaved(intentSent(put, saved, { description: "rain " }), { description: "rain " }, 2), now);
  assert.deepEqual(unsavedFields(after), {}, "also of a field that this save did not write");
  assert.equal(shownIntent(now, after).description, "rain ");

  const newer = live(intentSaved(intentSent(intentClicked(put, saved, { description: "rain " }, 3), saved, { description: "rain " }), { description: "rain " }, 2), now);
  assert.deepEqual(Object.keys(unsavedFields(newer)), ["description"], "that action still saves it");
  const on = type({ description: "rain and" }, now, newer);
  assert.deepEqual(on.description?.clicks, [3], "typed on");
  assert.deepEqual(unsavedFields(live(intentReleased(newer, 3), now)), {});
});

test("while an action waits, a field saved elsewhere is asked about, and the answer keeps the mark", () => {
  const values = { camera: "pan left" };
  const now = { ...saved, camera: "zoom" };
  const asked = live(intentClicked(type(values), saved, values, 1), now);
  assert.deepEqual(askedFields(asked), ["camera"]);
  assert.equal(live(asked, now), asked);
  assert.deepEqual(keepField(asked, "camera", now).camera, { value: "pan left", on: "zoom", clicks: [1] });
  assert.deepEqual(fieldsToSave(type(values), now, {}, positions).left, ["camera"], "the action does not write over it");
  const refused = intentRefused(intentSent(type({ camera: "" }, saved, intentClicked(type(values), saved, values, 2)), saved, values), values, positions);
  assert.deepEqual(refused.camera?.clicks, [2], "a refused save takes no mark of another click");
});

/** The camera saved without the space the user typed after it, changed for the action of click 1, and put back. */
function putBackToStored() {
  const now = { ...saved, camera: "pan" };
  const stored = live(intentSaved(intentSent(type({ camera: "pan " }), saved, { camera: "pan " }), { camera: "pan " }, 0), now);
  const clicked = intentClicked(type({ camera: "zoom" }, now, stored), now, { camera: "zoom" }, 1);
  return { now, stored, put: live(type({ camera: "pan " }, now, clicked), now) };
}

test("a second click on a text kept as typed adds its mark: the first one and the text stay", () => {
  const { now, stored, put } = putBackToStored();
  const both = live(intentClicked(put, now, { camera: "pan " }, 2), now);
  assert.deepEqual(both.camera?.clicks, [1, 2]);
  const first = live(intentReleased(both, 2), now);
  assert.deepEqual(first.camera?.clicks, [1], "the first action still saves");
  assert.deepEqual(Object.keys(unsavedFields(live(type({ camera: "pan" }, now, first), now))), ["camera"], "also without the space");
  for (const [a, b] of [[1, 2], [2, 1]] as const) {
    assert.deepEqual(live(intentReleased(intentReleased(both, a), b), now), stored, "both ended without a save: no change, and the space stays");
  }
});

test("a save of a text kept as typed that waits, is given up or refused keeps the text and the marks of other clicks", () => {
  const { now, stored, put } = putBackToStored();
  const zoom = { camera: "zoom" };
  const both = live(intentClicked(put, now, { camera: "pan " }, 2), now);
  const queued = live(intentQueued(both, now, zoom, 1), now);
  assert.deepEqual([queued.camera?.queued, queued.camera?.clicks], [1, [2]]);
  assert.deepEqual(live(intentTurn(intentReleased(queued, 2), 1), now), stored, "given up");
  const sent = live(intentSent(intentTurn(queued, 1), now, zoom), now);
  assert.deepEqual(sent.camera?.clicks, [2]);
  const refused = live(intentRefused(sent, zoom, positions), now);
  assert.deepEqual(refused.camera?.clicks, [2]);
  assert.deepEqual(live(intentReleased(refused, 2), now), stored, "refused");
  assert.deepEqual(live(intentRefused(intentSent(stored, now, zoom), zoom, positions), now), stored);
  const landed = live(intentSaved(sent, zoom, 1), { ...saved, ...zoom });
  assert.deepEqual(landed.camera, { value: "pan ", on: "zoom", clicks: [2] }, "saved: the text put back is a change over it");
});

test("a field put back while an action waits follows a value saved elsewhere, without a question", () => {
  const { now, put } = putBackToStored();
  const plain = live(type({ camera: "" }, saved, intentClicked(type({ camera: "zoom" }), saved, { camera: "zoom" }, 1)));
  const elsewhere = { ...saved, camera: "tilt" };
  for (const [edit, before] of [[put, now], [plain, saved]] as const) {
    const after = live(live(edit, before), elsewhere);
    assert.equal(shownIntent(elsewhere, after).camera, "tilt");
    assert.deepEqual(askedFields(after), []);
    assert.deepEqual(after.camera?.clicks, [1], "the action has not ended");
    assert.deepEqual(live(intentReleased(after, 1), elsewhere), {});
  }
  const queued = type({ camera: "" }, saved, intentQueued(type({ camera: "zoom" }), saved, { camera: "zoom" }, 1));
  assert.deepEqual(live(intentTurn(live(queued, elsewhere), 1), elsewhere), {}, "the same after a save that waited");
});

test("a delayed save response does not bring a conflict when the user already typed on a newer saved value", () => {
  // User saves "rain"; event lands with "rain" and clears the edit; assistant saves "they leave";
  // user types "they leave now" on top of "they leave"; then the delayed response for "rain" arrives.
  const sent = intentSent(type({ description: "rain" }), saved, { description: "rain" });
  const afterEvent = live(sent, { description: "rain" });
  assert.deepEqual(afterEvent, {});
  const assistantNow = { ...saved, description: "they leave" };
  const typedOnAssistant = type({ description: "they leave now" }, assistantNow, afterEvent);
  const afterResponse = live(intentSaved(typedOnAssistant, { description: "rain" }, 1), { description: "they leave" });
  assert.deepEqual(askedFields(afterResponse), [], "no conflict prompt for the visible value the user typed over");
  assert.deepEqual(afterResponse, { description: { value: "they leave now", on: "they leave" } });
});

test("empty step rows are removed only for Save intent (dropEmpty) and kept for Generate", () => {
  const withEmpty = [step("turns"), step("")];
  // Save intent (`dropEmpty = true`): empty step row is removed while trailing spaces on non-empty steps stay.
  const sentSave = intentSent(type({ steps: withEmpty }), saved, { steps: withEmpty }, true);
  for (const after of [live(sentSave, { steps: [step("turns")] }), live(intentSaved(sentSave, { steps: withEmpty }, 1), { steps: [step("turns")] })]) {
    assert.deepEqual(shownIntent(saved, after).steps, [step("turns")], "empty step row is gone after Save intent");
    assert.deepEqual(after, {});
  }
  const withSpaceAndEmpty = [step("turns "), step("  ")];
  const sentSpaced = intentSent(type({ steps: withSpaceAndEmpty }), saved, { steps: withSpaceAndEmpty }, true);
  for (const after of [live(sentSpaced, { steps: [step("turns")] }), live(intentSaved(sentSpaced, { steps: withSpaceAndEmpty }, 1), { steps: [step("turns")] })]) {
    assert.deepEqual(shownIntent(saved, after).steps, [step("turns ")], "trailing space stays, empty row is gone");
    assert.deepEqual(unsavedFields(after), {});
  }
  // Generate (`dropEmpty = false`): empty step row stays on screen so focus is never lost.
  const sentGen = intentSent(type({ steps: withEmpty }), saved, { steps: withEmpty });
  for (const after of [live(sentGen, { steps: [step("turns")] }), live(intentSaved(sentGen, { steps: withEmpty }, 1), { steps: [step("turns")] })]) {
    assert.deepEqual(shownIntent(saved, after).steps, withEmpty, "empty step row stays after Generate");
    assert.deepEqual(unsavedFields(after), {});
  }
});
