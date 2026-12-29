import assert from "node:assert/strict";
import { test } from "node:test";
import {
  type ImportAnswer,
  addToNotice,
  canUndo,
  importedText,
  skippedText,
  sourceLabel,
} from "../../src/workspaces/arrange/importNotice.ts";
import { importProgressText } from "../../src/workspaces/arrange/importState.ts";

const answer = (ids: string[], revision: number, extra: Partial<ImportAnswer> = {}): ImportAnswer => ({
  cuts: ids.map((id) => ({ id })),
  skipped: [],
  replacedBlank: false,
  project: { session: "s1", revision },
  ...extra,
});

test("the notice names where the cuts came from", () => {
  assert.equal(sourceLabel({ folder: "C:\\work\\ep01\\" }), "ep01/");
  assert.equal(sourceLabel({ folder: "/work/ep01" }), "ep01/");
  assert.equal(sourceLabel({ zip: "/work/pages.zip" }), "pages.zip");
  assert.equal(sourceLabel({ files: ["/work/a.png"] }), "a.png");
  assert.equal(sourceLabel({ files: ["/work/a.png", "/work/b.png"] }), null);
});

test("one import: count, source, blank cut replaced, and Undo for its revision", () => {
  const skipped = [{ name: "notes.txt", reason: "not an image" }];
  const notice = addToNotice(null, { folder: "/w/ep01" }, answer(["c001", "c002"], 3, { replacedBlank: true, skipped }));
  assert.deepEqual(notice, {
    count: 2,
    source: "ep01/",
    replacedBlank: true,
    skipped,
    undo: { ids: ["c001", "c002"], restoreBlank: true, session: "s1", revision: 3 },
  });
  assert.equal(importedText(notice), "Imported 2 cuts from ep01/ · the blank cut was replaced");
  assert.equal(canUndo(notice, { session: "s1", revision: 3 }), true);
  assert.equal(canUndo(notice, { session: "s1", revision: 4 }), false, "the project changed since");
  assert.equal(canUndo(notice, { session: "s2", revision: 3 }), false, "another opening of the project");
  assert.equal(canUndo({ ...notice, undo: null }, { session: "s1", revision: 3 }), false);
});

test("imports started together add up, and Undo takes all of them back", () => {
  const first = addToNotice(null, { files: ["/w/a.png"] }, answer(["c001"], 1, { replacedBlank: true }));
  const both = addToNotice(first, { zip: "/w/p.zip" }, answer(["c002", "c003"], 2, { skipped: [{ name: "x.psd", reason: "unsupported image format" }] }));
  assert.equal(importedText(both), "Imported 3 cuts · the blank cut was replaced");
  assert.deepEqual(both.undo, { ids: ["c001", "c002", "c003"], restoreBlank: true, session: "s1", revision: 2 });
  assert.equal(both.skipped.length, 1);
  assert.equal(addToNotice({ ...first, undo: null }, { zip: "/w/p.zip" }, answer(["c002"], 2)).undo, null);
  assert.equal(importedText(addToNotice(null, { files: ["/w/a.png"] }, answer(["c001"], 1))), "Imported 1 cut from a.png");
});

test("skipped files are listed by name and reason", () => {
  const two = [
    { name: "notes.txt", reason: "not an image" },
    { name: "c013.psd", reason: "unsupported image format" },
  ];
  assert.equal(skippedText(two), "2 files could not be read: notes.txt (not an image), c013.psd (unsupported image format)");
  assert.equal(skippedText(two.slice(0, 1)), "1 file could not be read: notes.txt (not an image)");
  assert.equal(skippedText([...two, ...two], 2), "4 files could not be read: notes.txt (not an image), c013.psd (unsupported image format), and 2 more");
});

test("import progress text formats generic and counted progress", () => {
  assert.equal(importProgressText(null), "Importing…");
  assert.equal(importProgressText({ done: 0, total: 0, imported: 0, skipped: 0 }), "Importing…");
  assert.equal(importProgressText({ done: 16, total: 50, imported: 16, skipped: 0 }), "Importing… 16 / 50");
});
