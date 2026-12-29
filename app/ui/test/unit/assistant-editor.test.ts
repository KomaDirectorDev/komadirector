// The assistant message editor's pure parts: chips, @-mention queries and suggestions, and the
// request body (images as images only when the agent takes them, everything else as references).
import type { Schema } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  type Chip,
  MAX_MENTIONS,
  addChips,
  cutChip,
  mentionQuery,
  mentionables,
  pathChips,
  promptBody,
  removeQuery,
  suggestions,
} from "../../src/assistant/editor.ts";
import { MAX_ATTACHMENTS } from "../../src/assistant/model.ts";

const project = {
  cuts: [
    { id: "c1", name: "img001.png" },
    { id: "c2", name: "img002.png" },
    { id: "c3", name: null },
  ],
  timeline: [{ ref: "c1" }, { ref: "runs/r1/candidate_00.png" }],
} as unknown as Schema<"Project">;

test("mentionables lists cuts, the gaps between neighbours and timeline items", () => {
  assert.deepEqual(mentionables(project).map((c) => c.label), [
    "img001.png", "img002.png", "c3", "img001.png → img002.png", "img002.png → c3", "#1 img001.png", "#2 candidate_00.png",
  ]);
  assert.deepEqual(cutChip(project, "c2"), { kind: "cut", id: "c2", label: "img002.png" });
  assert.equal(cutChip(project, "nope"), null);
});

test("mentionQuery finds the @word at the caret, only at a word start", () => {
  assert.deepEqual(mentionQuery("fill @img0", 10), { start: 5, query: "img0" });
  assert.deepEqual(mentionQuery("@", 1), { start: 0, query: "" });
  assert.equal(mentionQuery("mail me@home", 12), null);
  assert.equal(mentionQuery("@img done", 9), null);
  assert.deepEqual(mentionQuery("@img done", 4), { start: 0, query: "img" });
});

test("suggestions match labels, prefix first, without chips already taken", () => {
  const all = mentionables(project);
  assert.deepEqual(suggestions(all, "002").map((c) => c.label), ["img002.png", "img001.png → img002.png", "img002.png → c3"]);
  assert.deepEqual(suggestions(all, "c3").map((c) => c.label), ["c3", "img002.png → c3"]);
  const taken = [all[2]!];
  assert.deepEqual(suggestions(all, "c3", taken).map((c) => c.label), ["img002.png → c3"]);
  assert.equal(suggestions(all, "").length, 7);
});

test("removeQuery takes the @word out and keeps one space", () => {
  assert.deepEqual(removeQuery("fill @img the gap", 5, "img"), { text: "fill the gap", caret: 5 });
  assert.deepEqual(removeQuery("@img", 0, "img"), { text: "", caret: 0 });
});

test("pathChips and addChips: images or files, once each, within the limits", () => {
  const chips = pathChips(["C:\\in\\a.PNG", "/in/ep01", "/in/pages.zip"]);
  assert.deepEqual(chips.map((c) => [c.kind, c.label]), [["image", "a.PNG"], ["file", "ep01"], ["file", "pages.zip"]]);
  assert.equal(addChips(chips, chips).length, 3);
  const images = pathChips(["/1.png", "/2.png", "/3.png", "/4.png", "/5.png"]);
  assert.equal(addChips([], images).length, MAX_ATTACHMENTS);
  const many: Chip[] = Array.from({ length: 30 }, (_, i) => ({ kind: "timeline", index: i, label: `#${i}` }));
  assert.equal(addChips([], many).length, MAX_MENTIONS);
});

test("promptBody: images go as images only when the agent takes them", () => {
  const chips: Chip[] = [
    { kind: "cut", id: "c1", label: "a" },
    { kind: "gap", after: "c1", before: "c2", label: "a → b" },
    { kind: "timeline", index: 1, label: "" },
    { kind: "image", path: "/r.png", label: "r.png" },
    { kind: "file", path: "/ep01", label: "ep01" },
  ];
  const refs = [
    { kind: "cut", id: "c1" },
    { kind: "gap", after: "c1", before: "c2" },
    { kind: "timeline", index: 1 },
  ];
  assert.deepEqual(promptBody("go", chips, true), { text: "go", images: ["/r.png"], mentions: [...refs, { kind: "file", path: "/ep01" }] });
  assert.deepEqual(promptBody("go", chips, false), {
    text: "go",
    images: [],
    mentions: [...refs, { kind: "file", path: "/r.png" }, { kind: "file", path: "/ep01" }],
  });
});
