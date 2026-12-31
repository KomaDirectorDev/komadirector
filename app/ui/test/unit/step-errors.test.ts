// Preprocessing steps that were not saved are named until the user saves steps again, also when their cut is gone.
import assert from "node:assert/strict";
import { test } from "node:test";
import { stepErrorsIn, stepsNotSaved, stepsSaving, useStepErrors } from "../../src/workspaces/arrange/stepErrors.ts";

const shown = (opening: string) => stepErrorsIn(useStepErrors.getState(), opening);

test("every failed save is named, also when another one started before it failed; the next save takes them away", () => {
  stepsSaving("o1");
  stepsSaving("o1");
  stepsNotSaved("o1", "c1", new Error("unknown cut 'c1'"));
  stepsNotSaved("o1", "c2", new Error("disk full"));
  assert.equal(shown("o1"), "The preprocessing steps of cut c1 were not saved: unknown cut 'c1'. The preprocessing steps of cut c2 were not saved: disk full");
  stepsSaving("o1");
  assert.equal(shown("o1"), null);
});

test("another project does not show them, and a late failure of the old one does not touch the new one's", () => {
  stepsSaving("o1");
  stepsNotSaved("o1", "c1", new Error("no"));
  assert.equal(shown("o2"), null);
  stepsSaving("o2");
  stepsNotSaved("o2", "c5", new Error("disk full"));
  stepsNotSaved("o1", "c1", new Error("late"));
  assert.equal(shown("o2"), "The preprocessing steps of cut c5 were not saved: disk full");
});
