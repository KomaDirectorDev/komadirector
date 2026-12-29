// The words and the one-click target of the notice about kept untitled projects.
import assert from "node:assert/strict";
import { test } from "node:test";
import { keptLabel, keptNotice } from "../../src/frame/keptNotice.ts";

const kept = (...folders: string[]) => folders.map((folder) => ({ folder }));

test("a kept project is told apart by its cuts and when it changed, not by its folder", () => {
  const at = new Date(2026, 11, 25, 9, 5).getTime() / 1000;
  assert.match(keptLabel({ cuts: 1, modified: at }, "en-US"), /^Untitled · 1 cut · changed Dec 25, 2026, 9:05\sAM$/);
  assert.match(keptLabel({ cuts: 12, modified: at }, "en-US"), /^Untitled · 12 cuts · /);
});

test("one kept project is reopened directly; of several, only the one just left", () => {
  assert.deepEqual(keptNotice(kept("a"), null, "open"), { folders: ["a"], reopenFolder: "a" });
  assert.deepEqual(keptNotice(kept("a", "b"), null, "open"), { folders: ["a", "b"], reopenFolder: null });
  assert.deepEqual(keptNotice(kept("a", "b"), "b", "open"), { folders: ["a", "b"], reopenFolder: "b" });
});

test("the project just left counts before the core lists it, and the open one never does", () => {
  assert.deepEqual(keptNotice([], "a", "open"), { folders: ["a"], reopenFolder: "a" });
  assert.deepEqual(keptNotice(kept("a", "open"), "open", "open"), { folders: ["a"], reopenFolder: "a" });
  assert.deepEqual(keptNotice([], null, "open"), { folders: [], reopenFolder: null });
});
