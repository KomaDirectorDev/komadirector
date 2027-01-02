// What the user is told about input whose gap is gone; DroppedInputs.tsx shows it, edits-kept.test.ts tests that.
import assert from "node:assert/strict";
import { test } from "node:test";
import { type DroppedInput, droppedByGap, goneIntents, gonePrompts, goneSuggestions, intentText } from "../../src/workspaces/fill/droppedInputs.ts";
import { type Gap, readIntent } from "../../src/workspaces/fill/model.ts";
import type { SuggestionsByGap } from "../../src/workspaces/fill/stepSuggestions.ts";

const mask: DroppedInput = { gap: "c1->c2", what: "the mask", text: null };
const prompt: DroppedInput = { gap: "c1->c2", what: "the prompt", text: "she turns" };
const other: DroppedInput = { gap: "c2->c3", what: "the prompt", text: "rain" };

test("dropped inputs are told together per gap, in their order", () => {
  assert.deepEqual(droppedByGap([mask, other, prompt]), [["c1->c2", [mask, prompt]], ["c2->c3", [other]]]);
  assert.deepEqual(droppedByGap([]), []);
});

test("an intent is given as its written parts, one per line", () => {
  const steps = [{ text: "lifts her hand", at: 0.3, keyId: null }, { text: " ", at: 0.5, keyId: null }];
  assert.equal(intentText({ description: " she waves ", camera: "pan left", keep: "hat\ncoat", avoid: "", steps }),
    "she waves\nlifts her hand\npan left\nhat\ncoat");
  assert.equal(intentText({ description: "", camera: "", keep: "", avoid: "", steps: [] }), "");
});

const record = {
  after: "c1", before: "c2", children: [], prompt: { text: "she turns", by: null, negative: "" },
  intent: { description: "she waves", steps: [], camera: "", keep: [], avoid: [] },
} as unknown as Gap;
/** The gap c1->c2 is gone, its record is still there; c2->c3 is there. */
const now = { gaps: [{ key: "c2->c3" }], records: [record] };
const idle = () => false;

test("an intent whose gap is gone is named only when it says something else than the project", () => {
  const saved = readIntent(record);
  const typed = { ...saved, description: "she runs" };
  assert.deepEqual(goneIntents({ "c1->c2": typed, "c2->c3": typed }, now, idle),
    { keys: ["c1->c2"], inputs: [{ gap: "c1->c2", what: "the intent", text: "she runs" }] });
  assert.deepEqual(goneIntents({ "c1->c2": saved }, now, idle), { keys: ["c1->c2"], inputs: [] }, "typed and taken back");
  assert.deepEqual(goneIntents({ "c1->c2": typed }, now, () => true), { keys: [], inputs: [] }, "its save is still running");
});

test("a prompt whose gap is gone is named only when it says something else than the project", () => {
  assert.deepEqual(gonePrompts({ "text c1->c2": { value: "she runs" }, "text c2->c3": { value: "rain" } }, now, idle),
    { keys: ["text c1->c2"], inputs: [{ gap: "c1->c2", what: "the prompt", text: "she runs" }] });
  assert.deepEqual(gonePrompts({ "text c1->c2": { value: "she turns" }, "negative c1->c2": { value: "" } }, now, idle),
    { keys: ["text c1->c2", "negative c1->c2"], inputs: [] }, "typed and taken back");
  assert.deepEqual(gonePrompts({ "negative c1->c9": { value: "hat" } }, now, idle).inputs,
    [{ gap: "c1->c9", what: "the negative prompt", text: "hat" }], "a gap without a record has nothing saved");
  assert.deepEqual(gonePrompts({ "text c1->c2": { value: "she runs" } }, now, () => true), { keys: [], inputs: [] });
  assert.deepEqual(gonePrompts({ "text c1->c2": { value: "x", saved: { opening: "w1", revision: 2 } } }, now, idle).keys, [], "it is saved");
});

test("suggested steps whose gap is gone are named once with their text", () => {
  const all: SuggestionsByGap = {
    "c1->c2": {
      description: "she waves",
      items: [
        { id: 0, text: "she stops first", original: "lifts hand", at: 0.33 },
        { id: 1, text: "smiles", original: "smiles", at: 0.67 },
      ],
      suggesting: false,
      message: "",
    },
    "c2->c3": {
      description: "rain",
      items: [{ id: 0, text: "drops fall", original: "drops fall", at: 0.5 }],
      suggesting: false,
      message: "",
    },
  };
  assert.deepEqual(goneSuggestions(all, {}, now), {
    keys: ["c1->c2"],
    inputs: [
      { gap: "c1->c2", what: "a suggested step", text: "she stops first" },
      { gap: "c1->c2", what: "a suggested step", text: "smiles" },
    ],
  });

  // When the description had changed elsewhere before the gap went away, only edited suggestions are named.
  const staleAll: SuggestionsByGap = {
    "c1->c2": { ...all["c1->c2"]!, description: "old description" },
  };
  assert.deepEqual(goneSuggestions(staleAll, {}, now), {
    keys: ["c1->c2"],
    inputs: [{ gap: "c1->c2", what: "a suggested step", text: "she stops first" }],
  });

  // Hidden unedited suggestions (or an empty suggesting slot) are cleaned up without a line.
  const hiddenOnly: SuggestionsByGap = {
    "c1->c2": { description: "old description", items: [{ id: 0, text: "smiles", original: "smiles", at: 0.5 }], suggesting: false, message: "" },
  };
  assert.deepEqual(goneSuggestions(hiddenOnly, {}, now), { keys: ["c1->c2"], inputs: [] });

  // An unsaved intent draft's description is used when checking visibility.
  const withDraft = { "c1->c2": { ...readIntent(record), description: "old description" } };
  assert.deepEqual(goneSuggestions(hiddenOnly, withDraft, now), {
    keys: ["c1->c2"],
    inputs: [{ gap: "c1->c2", what: "a suggested step", text: "smiles" }],
  });

  // When another client deletes a cut, the gap record is gone from `records` too; unedited suggestions from the
  // gap's previous description are still named (while ones already hidden by an earlier description change are not).
  assert.deepEqual(goneSuggestions(all, {}, { gaps: [{ key: "c2->c3" }], records: [] }, [record]), {
    keys: ["c1->c2"],
    inputs: [
      { gap: "c1->c2", what: "a suggested step", text: "she stops first" },
      { gap: "c1->c2", what: "a suggested step", text: "smiles" },
    ],
  });
  // Also when the gap has an unsaved Intent field (e.g. a step was added), so `drafts[key]` exists with empty description.
  const draftWithStep = { "c1->c2": { description: "", camera: "", keep: "", avoid: "", steps: [{ text: "turns", at: 0.5, keyId: null }] } };
  assert.deepEqual(goneSuggestions(all, draftWithStep, { gaps: [{ key: "c2->c3" }], records: [] }, [record]), {
    keys: ["c1->c2"],
    inputs: [
      { gap: "c1->c2", what: "a suggested step", text: "she stops first" },
      { gap: "c1->c2", what: "a suggested step", text: "smiles" },
    ],
  });
  assert.deepEqual(goneSuggestions(hiddenOnly, {}, { gaps: [{ key: "c2->c3" }], records: [] }, [record]), {
    keys: ["c1->c2"],
    inputs: [],
  });
});
