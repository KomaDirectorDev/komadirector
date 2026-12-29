// The order of the user's saves of intents, which outlives a visit to Fill.
import assert from "node:assert/strict";
import { test } from "node:test";
import { IntentOrder, intentOrderOf } from "../../src/workspaces/fill/intentOrder.ts";

test("a save asked for later wins over a batch that is still running, for its gap only", () => {
  const order = new IntentOrder();
  const batch = order.click();
  const save = order.click();
  assert.equal(order.newerSaved("a|b", batch), false, "asked for, but not saved yet");
  order.saved("a|b", save, { camera: "pan left" });
  assert.equal(order.newerSaved("a|b", batch), true);
  assert.equal(order.newerSaved("b|c", batch), false);
  assert.equal(order.newerSaved("a|b", save), false, "not over itself");
  assert.equal(order.newerSaved("a|b", order.click()), false, "asked for after it");
});

test("a batch that saves after a click does not hold back what was asked for at that click", () => {
  const order = new IntentOrder();
  const batch = order.click();
  const save = order.click();
  order.saved("a|b", batch, { description: "old" });
  assert.equal(order.newerSaved("a|b", save), false);
  order.saved("a|b", save, { description: "new" });
  order.saved("a|b", batch, { camera: "late answer" });
  assert.equal(order.newerSaved("a|b", batch), true, "a late answer of the batch does not hide the newer save");
});

test("only what was saved since the click counts as the user's own", () => {
  const order = new IntentOrder();
  order.saved("a|b", order.click(), { description: "before" });
  const click = order.click();
  assert.deepEqual(order.wroteSince("a|b", click), {});
  order.saved("a|b", order.click(), { camera: "since" });
  assert.deepEqual(order.wroteSince("a|b", click), { camera: "since" });
});

test("every visit to Fill shares the order of the opening; another opening has its own", () => {
  const first = intentOrderOf("one");
  const batch = first.click();
  intentOrderOf("one").saved("a|b", intentOrderOf("one").click(), { camera: "pan left" }); // Fill left and shown again
  assert.equal(first.newerSaved("a|b", batch), true);
  assert.notEqual(intentOrderOf("two"), first);
});
