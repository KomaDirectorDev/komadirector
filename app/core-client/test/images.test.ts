import assert from "node:assert/strict";
import { test } from "node:test";

import { imageUrls, widthTier } from "../src/index.ts";

test("widths snap up to the core's tiers", () => {
  assert.deepEqual([0, -5, 1, 128, 129, 300, 1024, 1500, 2048, 2049, Number.NaN].map(widthTier), [
    0, 0, 128, 128, 256, 512, 1024, 2048, 2048, 0, 0,
  ]);
});

test("image URLs are built in one place, with the token and an encoded path", () => {
  const urls = imageUrls("http://127.0.0.1:5000/", "t&k");
  assert.equal(urls.imageUrl("c001", 300), "http://127.0.0.1:5000/img/cut/c001?w=512&token=t%26k");
  assert.equal(
    urls.imageUrl("c001", 0, { derived: true }),
    "http://127.0.0.1:5000/img/cut/c001?w=0&derived=true&token=t%26k",
  );
  assert.equal(
    urls.fileUrl("runs/ab 1/candidate #1.png", 100),
    "http://127.0.0.1:5000/img/file/runs/ab%201/candidate%20%231.png?w=128&token=t%26k",
  );
  assert.equal(urls.clipUrl("runs/j 1/clip.gif"), "http://127.0.0.1:5000/clip/file/runs/j%201/clip.gif?token=t%26k");
});
