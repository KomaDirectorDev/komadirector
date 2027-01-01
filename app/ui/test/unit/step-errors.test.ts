// Preprocessing steps that were not saved are named until the user dismisses that or saves steps of the same cut.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { dismissStepErrors, stepErrorsIn, stepsNotSaved, stepsSaved, useStepErrors } from "../../src/workspaces/arrange/stepErrors.ts";

const shown = (opening: string) => stepErrorsIn(useStepErrors.getState().errors, opening);
beforeEach(() => useStepErrors.setState({ errors: [] }));

test("each cut's failed save is named until steps of that cut are saved", () => {
  stepsNotSaved("o1", "c1", new Error("unknown cut 'c1'"));
  stepsNotSaved("o1", "c2", new Error("disk full"));
  assert.equal(shown("o1"), "The preprocessing steps of cut c1 were not saved: unknown cut 'c1'. The preprocessing steps of cut c2 were not saved: disk full");
  stepsSaved("o1", "c3");
  stepsSaved("o1", "c2");
  assert.equal(shown("o1"), "The preprocessing steps of cut c1 were not saved: unknown cut 'c1'");
});

test("a cut whose save fails again is named once, with the newest reason", () => {
  stepsNotSaved("o1", "c1", new Error("disk full"));
  stepsNotSaved("o1", "c1", new Error("no answer"));
  assert.equal(shown("o1"), "The preprocessing steps of cut c1 were not saved: no answer");
});

test("Dismiss takes them away", () => {
  stepsNotSaved("o1", "c1", new Error("no"));
  dismissStepErrors("o1");
  assert.equal(shown("o1"), null);
});

test("another project does not show them, and nothing that ends late touches its own", () => {
  stepsNotSaved("o1", "c1", new Error("no"));
  assert.equal(shown("o2"), null);
  stepsNotSaved("o2", "c1", new Error("disk full"));
  stepsNotSaved("o1", "c2", new Error("late"));
  stepsSaved("o1", "c1");
  assert.equal(shown("o2"), "The preprocessing steps of cut c1 were not saved: disk full");
});
