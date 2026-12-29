// What Generate in Fill sends for a gap. The table is shared with the core's test of the assistant's
// generate_candidates (core/tests/test_generation_input.py): when one side changes, its test fails until the table is
// changed too, and then the other side's test fails.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";
import { type ProjectView, activeGapList, gapKey, generationInput, readIntent } from "../../src/workspaces/fill/model.ts";

interface Case {
  name: string;
  after: string;
  before: string;
  usesIntent: boolean;
  input: Record<string, unknown>;
}

const table = JSON.parse(readFileSync(new URL("../../../../core/tests/fixtures/generation-input.json", import.meta.url), "utf8")) as {
  project: ProjectView["project"]; cases: Case[];
};

describe("the input of a generation, by the table shared with the core", () => {
  const pairs = activeGapList({ project: table.project });
  const inputOf = ({ after, before, usesIntent }: Case, choice: { count: number; role: "generate" | "motion" }) => {
    const pair = pairs.find(({ key }) => key === gapKey(after, before));
    assert.ok(pair);
    const { text = "", negative = "" } = pair.gap?.prompt ?? {};
    return generationInput(table.project, pair, readIntent(pair.gap), { prompt: text, negative, usesIntent, ...choice });
  };

  for (const one of table.cases) {
    test(one.name, () => assert.deepEqual(inputOf(one, { count: 2, role: "generate" }), one.input));
  }

  test("a motion plugin gets the frame rate in place of the count, which stays between 1 and 16", () => {
    const one = table.cases[0]!;
    const still = Object.entries(one.input).filter(([name]) => name !== "count");
    assert.deepEqual(inputOf(one, { count: 2, role: "motion" }), { ...Object.fromEntries(still), fps: 30 });
    const counts = [99, 0, Number.NaN].map((count) => (inputOf(one, { count, role: "generate" }) as { count: number }).count);
    assert.deepEqual(counts, [16, 1, 1]);
  });
});
