// The order of the user's saves of intents, which outlives a visit to Fill.
import assert from "node:assert/strict";
import { test } from "node:test";
import { CoreError } from "@komadirector/core-client";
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

/** A request that ends when the test says so. */
function request() {
  let answer!: () => void;
  let fail!: (reason: unknown) => void;
  const sent = new Promise<void>((resolve, reject) => {
    answer = resolve;
    fail = reject;
  });
  return { sent, answer, fail };
}
const LONG = 60_000;

test("a batch waits for a newer save on its way, and only for its gap", async () => {
  const order = new IntentOrder();
  const batch = order.click();
  const save = order.click();
  const newer = request();
  const saving = order.inTurn("a|b", save, LONG, async () => {
    await newer.sent;
    order.saved("a|b", save, { camera: "pan left" });
  });
  assert.equal(order.newerUnanswered("a|b", batch), true, "on its way");
  assert.equal(order.newerUnanswered("b|c", batch), false);
  assert.equal(order.newerUnanswered("a|b", save), false, "not over itself");
  const seen: boolean[] = [];
  const older = order.inTurn("a|b", batch, LONG, async () => void seen.push(order.newerSaved("a|b", batch), order.newerUnanswered("a|b", batch)));
  let other = false;
  await order.inTurn("b|c", batch, LONG, async () => void (other = true));
  assert.equal(other, true);
  assert.deepEqual(seen, [], "still waiting");
  newer.answer();
  await Promise.all([saving, older]);
  assert.deepEqual(seen, [true, false], "saved, and answered");
});

test("a newer save whose answer was lost counts as one the core may have; a refused one does not", async () => {
  const lost = [new CoreError("NetworkError", "gone", 0), new CoreError("HTTPError", "broken", 500), new Error("unknown")];
  const conflict = new CoreError("IntentConflictError", "changed", 409);
  for (const [error, counts] of [...lost.map((one) => [one, true] as const), [conflict, false], [new Error("not saved", { cause: conflict }), false]] as const) {
    const order = new IntentOrder();
    const batch = order.click();
    await assert.rejects(order.inTurn("a|b", order.click(), LONG, () => Promise.reject(error)), error);
    assert.equal(order.newerUnanswered("a|b", batch), counts, `${error.name}: ${error.message}`);
    const later = order.click();
    assert.equal(order.newerUnanswered("a|b", later), false, "a save asked for later is not held back");
    order.saved("a|b", later, {});
    assert.deepEqual([order.newerUnanswered("a|b", batch), order.newerSaved("a|b", batch)], [false, true], "that one saved takes its place");
  }
});

test("a request that is never answered is waited for only so long", async () => {
  const order = new IntentOrder();
  const batch = order.click();
  const never = request();
  void order.inTurn("a|b", order.click(), LONG, () => never.sent);
  let unanswered: boolean | undefined;
  await order.inTurn("a|b", batch, 20, async () => void (unanswered = order.newerUnanswered("a|b", batch)));
  assert.equal(unanswered, true, "it goes on, and hears that the newer one may be saved");
});

test("the next request goes out at once with none before it, and after a failed one", async () => {
  const order = new IntentOrder();
  let sent = 0;
  const first = order.inTurn("a|b", order.click(), LONG, () => {
    sent += 1;
    return Promise.reject(new CoreError("IntentConflictError", "changed", 409));
  });
  assert.equal(sent, 1, "in the same turn");
  const second = order.inTurn("a|b", order.click(), LONG, async () => void (sent += 1));
  await assert.rejects(first);
  await second;
  assert.equal(sent, 2);
});
