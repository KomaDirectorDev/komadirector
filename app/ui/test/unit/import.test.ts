import assert from "node:assert/strict";
import { test } from "node:test";
import { importRequests } from "../../src/workspaces/arrange/importPaths.ts";

test("images are grouped, zips and folders are separate imports", () => {
  assert.deepEqual(importRequests(["/a/1.PNG", "/a/pages.zip", "C:\\b\\2.jpg", "/c/folder", "/a/3.webp"]), [
    { files: ["/a/1.PNG", "C:\\b\\2.jpg", "/a/3.webp"] },
    { zip: "/a/pages.zip" },
    { folder: "/c/folder" },
  ]);
  assert.deepEqual(importRequests([]), []);
});

test("a dropped .json is a storyboard import (FR-5)", () => {
  assert.deepEqual(importRequests(["/w/sample/storyboard.json", "/a/1.png", "C:\\w\\Other.JSON"]), [
    { storyboard: "/w/sample/storyboard.json" },
    { files: ["/a/1.png"] },
    { storyboard: "C:\\w\\Other.JSON" },
  ]);
});
