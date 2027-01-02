// Suggested intent steps when the gap's description changes elsewhere (point 4).
import assert from "node:assert/strict";
import { test } from "node:test";
import { goneSuggestions } from "../../src/workspaces/fill/droppedInputs.ts";
import {
  type GapSuggestions, SUGGESTIONS_DISCARDED_MESSAGE, type SuggestionsByGap, editSuggestion, isEditedSuggestion, keepSuggestions, liveSuggestions, suggestionsFor, withAnswer,
} from "../../src/workspaces/fill/stepSuggestions.ts";

const gapSuggestions = (description: string, items: GapSuggestions["items"]): SuggestionsByGap => ({
  "c1->c2": { description, items, suggesting: false, message: "" },
});

const step = (id: number, text: string, original = text, at = 0.5) => ({ id, text, original, at });

test("unedited suggestions show for their description (trimmed) and hide when it changes elsewhere", () => {
  const all = gapSuggestions("she waves ", [step(0, "lifts hand"), step(1, "smiles")]);
  assert.equal(isEditedSuggestion(all["c1->c2"]!.items[0]!), false);
  assert.equal(suggestionsFor(all, "c1->c2", "she waves"), all["c1->c2"]);
  assert.equal(suggestionsFor(all, "c1->c2", "they leave"), undefined);
  assert.equal(suggestionsFor(all, "c2->c3", "she waves"), undefined);
});

test("edited suggestions stay visible with descriptionChanged when the description changes elsewhere", () => {
  const edited = step(0, "she stops first", "lifts hand", 0.33);
  const unedited = step(1, "smiles", "smiles", 0.67);
  const all = gapSuggestions("she waves", [edited, unedited]);

  const shown = suggestionsFor(all, "c1->c2", "they leave");
  assert.deepEqual(shown, {
    description: "she waves",
    items: [edited],
    suggesting: false,
    message: "",
    descriptionChanged: true,
  });

  // If the description goes back to the original, all suggestions show without a question.
  assert.equal(suggestionsFor(all, "c1->c2", "she waves"), all["c1->c2"]);
});

test("an edited suggestion typed back to the plugin text hides as unedited, while an emptied one stays", () => {
  const reverted = gapSuggestions("she waves", [step(0, "lifts hand", "lifts hand")]);
  assert.equal(suggestionsFor(reverted, "c1->c2", "they leave"), undefined);

  const emptied = gapSuggestions("she waves", [step(0, "", "lifts hand")]);
  assert.equal(suggestionsFor(emptied, "c1->c2", "they leave")?.descriptionChanged, true);
});

test("keepSuggestions binds only the edited suggestions to the new description and drops unedited ones", () => {
  const edited = step(0, "she stops first", "lifts hand", 0.33);
  const unedited = step(1, "smiles", "smiles", 0.67);
  const all = gapSuggestions("she waves", [edited, unedited]);

  const kept = keepSuggestions(all, "c1->c2", "they leave");
  assert.deepEqual(kept, {
    "c1->c2": { description: "they leave", items: [edited], suggesting: false, message: "" },
  });
  assert.equal(suggestionsFor(kept, "c1->c2", "they leave")?.descriptionChanged, undefined);
  assert.equal(suggestionsFor(kept, "c1->c2", "they leave")?.items.length, 1);
  // A second external description change asks again.
  assert.equal(suggestionsFor(kept, "c1->c2", "they run")?.descriptionChanged, true);

  // Keeping a gap with no edited suggestions drops it; an unknown gap is unchanged.
  assert.deepEqual(keepSuggestions(gapSuggestions("she waves", [unedited]), "c1->c2", "they leave"), {});
  assert.equal(keepSuggestions(all, "c2->c3", "they leave"), all);
});

test("a suggestion typed back to the plugin text while the question is open stays until the answer", () => {
  const all = gapSuggestions("she waves", [step(0, "she stops first", "lifts hand"), step(1, "smiles")]);
  const back = editSuggestion(all, "c1->c2", 0, "lifts hand", "they leave");
  assert.deepEqual(suggestionsFor(back, "c1->c2", "they leave")?.items.map((item) => item.text), ["lifts hand"]);
  assert.equal(suggestionsFor(back, "c1->c2", "they run")?.descriptionChanged, true, "also when the description changes again");
  const on = editSuggestion(back, "c1->c2", 0, "lifts hand high", "they leave");
  assert.equal(suggestionsFor(on, "c1->c2", "they leave")?.items[0]?.text, "lifts hand high");

  const kept = keepSuggestions(back, "c1->c2", "they leave");
  assert.deepEqual(kept["c1->c2"]?.items, [step(0, "lifts hand")]);
  assert.equal(suggestionsFor(kept, "c1->c2", "they run"), undefined, "after the answer it is unedited");

  const unasked = editSuggestion(all, "c1->c2", 0, "lifts hand", "she waves");
  assert.equal(suggestionsFor(unasked, "c1->c2", "they leave"), undefined, "typed back before the question: unedited");
  assert.equal(editSuggestion(all, "c2->c3", 0, "x", "they leave"), all);
});

test("an answer made from an earlier description replaces no edited suggestion", () => {
  const steps = [{ at: 0.4, text: "turns" }];
  const edited = gapSuggestions("she waves", [step(0, "she stops first", "lifts hand"), step(1, "smiles")]);
  const discarded = withAnswer(edited, "c1->c2", steps, "they leave");
  assert.deepEqual(discarded["c1->c2"]?.items, edited["c1->c2"]?.items);
  assert.equal(discarded["c1->c2"]?.message, SUGGESTIONS_DISCARDED_MESSAGE);
  const discardedEmpty = withAnswer(edited, "c1->c2", [], "they leave");
  assert.deepEqual(discardedEmpty["c1->c2"]?.items, edited["c1->c2"]?.items, "nor does an empty one");
  assert.equal(discardedEmpty["c1->c2"]?.message, SUGGESTIONS_DISCARDED_MESSAGE);
  assert.deepEqual(withAnswer(edited, "c1->c2", steps, "she waves ")["c1->c2"]?.items,
    [step(0, "she stops first", "lifts hand"), step(1, "turns", "turns", 0.4)], "the same description");
  const unedited = gapSuggestions("she waves", [step(0, "lifts hand")]);
  assert.deepEqual(withAnswer(unedited, "c1->c2", steps, "they leave")["c1->c2"]?.items, [step(0, "turns", "turns", 0.4)]);
  assert.match(withAnswer(unedited, "c1->c2", [], "she waves")["c1->c2"]!.message, /no steps/);
  assert.equal(withAnswer(unedited, "c2->c3", steps, "she waves"), unedited, "dropped meanwhile");
});

test("an answer for the same description comes after the edited suggestions and replaces the unedited ones", () => {
  const steps = [{ at: 0.3, text: "turns" }, { at: 0.6, text: "sits" }];
  const all = gapSuggestions("she waves", [step(0, "smiles"), step(3, "second", "x"), step(1, "", "y"), step(2, "nods")]);
  const texts = (now: SuggestionsByGap) => now["c1->c2"]!.items.map((item) => item.text);
  const answered = withAnswer(all, "c1->c2", steps, "she waves");
  assert.deepEqual(texts(answered), ["second", "", "turns", "sits"], "in their order, an emptied one too");
  assert.deepEqual(answered["c1->c2"]!.items.slice(0, 2).map((item) => item.id), [3, 1], "the fields stay the same");
  const again = withAnswer(editSuggestion(answered, "c1->c2", 5, "sits down", "she waves"), "c1->c2", steps, "she waves");
  assert.deepEqual(texts(again), ["second", "", "sits down", "turns", "sits"]);
  assert.equal(new Set(again["c1->c2"]!.items.map((item) => item.id)).size, 5, "no ID twice");
  assert.deepEqual(goneSuggestions(again, { "c1->c2": { description: "she waves", camera: "", keep: "", avoid: "", steps: [] } }, { gaps: [], records: [] })
    .inputs.map((input) => input.text), texts(again), "each is named once");
  assert.deepEqual(texts(withAnswer(all, "c1->c2", [], "she waves")), ["second", ""]);

  // Kept with Keep mine: one that is edited stays; one that says what the plugin suggested is unedited from then on.
  const asked = editSuggestion(gapSuggestions("she waves", [step(0, "mine", "a"), step(1, "z", "b")]), "c1->c2", 1, "b", "they leave");
  assert.deepEqual(texts(withAnswer(keepSuggestions(asked, "c1->c2", "they leave"), "c1->c2", steps, "they leave")), ["mine", "turns", "sits"]);
});

test("discarding a new suggestion response and errors during a conflict prompt show their message", () => {
  const edited = gapSuggestions("she waves", [step(0, "she stops first", "lifts hand")]);
  const discarded = withAnswer(edited, "c1->c2", [{ at: 0.4, text: "turns" }], "they leave");
  const shown = suggestionsFor(discarded, "c1->c2", "they leave");
  assert.equal(shown?.descriptionChanged, true);
  assert.match(shown?.message ?? "", /not applied/i, "discarded response tells the user");

  const withError: SuggestionsByGap = {
    "c1->c2": { ...edited["c1->c2"]!, message: "Plugin timed out" },
  };
  assert.equal(suggestionsFor(withError, "c1->c2", "they leave")?.message, "Plugin timed out", "error stays visible during conflict");
});

test("reverting an edited suggestion during a conflict prompt clears its edited flag once the description reverts", () => {
  const all = gapSuggestions("she waves", [step(0, "she stops first", "lifts hand")]);
  const reverted = editSuggestion(all, "c1->c2", 0, "lifts hand", "they leave");
  assert.equal(liveSuggestions(reverted, () => "they leave"), reverted, "unchanged while prompt is open");
  // Assistant reverts the description back to "she waves": liveSuggestions clears editedWhileAsked.
  const reconciled = liveSuggestions(reverted, () => "she waves");
  assert.equal(reconciled["c1->c2"]?.items[0]?.editedWhileAsked, undefined);
  assert.equal(suggestionsFor(reconciled, "c1->c2", "they run"), undefined, "later change asks no unnecessary prompt");
  // A fresh Suggest steps after reconciliation must not duplicate the reverted item either.
  const refreshed = withAnswer(reconciled, "c1->c2", [{ at: 0.5, text: "lifts hand" }], "she waves");
  assert.deepEqual(refreshed["c1->c2"]?.items.map((item) => item.text), ["lifts hand"]);
});
