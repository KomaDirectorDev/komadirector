// The label of an assistant message kept for another project against the contract's limit: the shell refuses a
// longer one, so it would get no answer and say that the window is not responding. Here and not in the UI's unit tests,
// whose coverage would count the whole contract package.
import { commands } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { test } from "node:test";
import { keptDraftLabel } from "../ui/src/assistant/draft.ts";

const START = 'the assistant message kept for the project "';

test("the label of a kept message fits the close answer, however long the folder name is", () => {
  const fits = (label: string) =>
    commands["window.closeAnswer"].args.safeParse({ request: 1, proceed: false, project: null, unapplied: [label] }).success;
  for (const name of ["n".repeat(155), "n".repeat(156), "n".repeat(255), "\u{1F600}".repeat(127), `n${"\u{1F600}".repeat(127)}`]) {
    const label = keptDraftLabel({ folder: "/a", name });
    assert.ok(fits(label), `${label.length} characters`);
    assert.ok(label.length >= 199 && label.startsWith(START) && label.endsWith('"'));
    assert.ok(name.startsWith(label.slice(START.length, -1)));
    assert.doesNotMatch(label, /\p{Surrogate}/u, "no half of a character is left");
  }
  assert.equal(keptDraftLabel({ folder: "/a", name: "n".repeat(155) }), `${START}${"n".repeat(155)}"`, "the longest one that fits is whole");
});
