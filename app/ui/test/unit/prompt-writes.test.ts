// The page's own prompt writes, which outlive a visit to Fill: their order and their identifiers.
import assert from "node:assert/strict";
import { test } from "node:test";
import { PromptWrites, promptWritesOf } from "../../src/workspaces/fill/promptWrites.ts";

const LONG = 60_000;
const GAP = "a->b";
const ask = (texts: { text?: string; negative?: string }, gap = GAP) => ({ gap, texts, by: null, visit: Symbol("visit") });
/** Lets everything that waits for no request go on. */
const settled = () => new Promise<void>((resolve) => setImmediate(resolve));

/** Requests that end when the test says so. */
function core() {
  const sent: { text: string; id: string; answer: () => void; fail: () => void }[] = [];
  const send = (text: string) => (id: string) =>
    new Promise<void>((resolve, reject) => sent.push({ text, id, answer: resolve, fail: () => reject(new Error("lost")) }));
  return { sent, send, texts: () => sent.map(({ text }) => text) };
}

test("a write goes out at once, with an identifier of its own that the core takes", async () => {
  const writes = new PromptWrites();
  const { sent, send } = core();
  const all = [writes.inTurn(ask({ text: "one" }), LONG, send("one")), writes.inTurn(ask({ text: "two" }, "b->c"), LONG, send("two"))];
  assert.equal(sent.length, 2, "in the same step: what is noted right before the request belongs to it");
  for (const { id } of sent) assert.match(id, /^[A-Za-z0-9-]{1,64}$/);
  assert.notEqual(sent[0]?.id, sent[1]?.id);
  for (const { answer } of sent) answer();
  await Promise.all(all);
});

test("a write waits for the one before it to its field, also of an earlier visit to Fill", async () => {
  const { sent, send, texts } = core();
  const first = promptWritesOf("one").inTurn(ask({ text: "put back" }), LONG, send("put back"));
  const other = promptWritesOf("one").inTurn(ask({ negative: "fog" }), LONG, send("negative"));
  const second = promptWritesOf("one").inTurn(ask({ text: "typed", negative: "snow" }), LONG, send("typed"));
  await settled();
  assert.deepEqual(texts(), ["put back", "negative"], "both of its fields have one before it");
  sent[0]?.answer();
  await settled();
  assert.equal(sent.length, 2);
  sent[1]?.fail();
  await assert.rejects(other);
  await settled();
  assert.deepEqual(texts(), ["put back", "negative", "typed"], "one that failed is over too");
  sent[2]?.answer();
  await Promise.all([first, second]);
  assert.notEqual(promptWritesOf("two"), promptWritesOf("one"), "another opening has its own");
});

test("a request that is never answered does not hold the next one for ever", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const writes = new PromptWrites();
  const { sent, send, texts } = core();
  void writes.inTurn(ask({ text: "hangs" }), 5_000, send("hangs"));
  const next = writes.inTurn(ask({ text: "typed" }), 5_000, send("typed"));
  t.mock.timers.tick(4_999);
  await settled();
  assert.deepEqual(texts(), ["hangs"]);
  t.mock.timers.tick(1);
  await settled();
  assert.deepEqual(texts(), ["hangs", "typed"]);
  sent[1]?.answer();
  await next;
});

test("a write that turns out to be in says which of its fields a newer one went out to", () => {
  const writes = new PromptWrites();
  const said: string[][] = [];
  const begin = (id: string, texts: { text?: string; negative?: string }, gap = GAP) =>
    writes.begin({ id, gap, texts, by: null, onIn: (_at, overtaken) => said.push([id, ...overtaken]) });
  const at = (revision: number) => ({ opening: "one", revision });
  const both = begin("both", { text: "one", negative: "fog" });
  writes.unanswered(both);
  const newer = begin("newer", { text: "two" });
  begin("elsewhere", { negative: "snow" }, "b->c");
  assert.equal(writes.named("both", GAP, "negative", at(2))?.late, false);
  writes.answered(newer, at(3));
  assert.deepEqual(said, [["both", "text"], ["newer"]]);

  const older = begin("older", { text: "three" });
  writes.unanswered(older);
  writes.answered(begin("newest", { text: "four" }), at(4));
  assert.equal(writes.named("older", GAP, "text", at(5))?.late, true, "it came after the newer one and replaced it");
  assert.deepEqual(said.slice(2), [["newest"], ["older"]], "so the field shows its text");
});

test("a write is known as this page's until its request is over and a version showed it", () => {
  const writes = new PromptWrites();
  const at = { opening: "one", revision: 2 };
  const write = writes.begin({ id: "w", gap: GAP, texts: { text: "one" }, by: null, onIn: () => {} });
  assert.ok(writes.named("w", GAP, "text", at));
  writes.shown(2);
  assert.equal(writes.unanswered(write), true, "it is in, although its answer was lost");
  writes.shown(2);
  assert.equal(writes.named("w", GAP, "text", at), undefined);
  const refused = writes.begin({ id: "r", gap: GAP, texts: { text: "two" }, by: null, onIn: () => assert.fail("not in") });
  writes.refused(refused);
  writes.answered(refused, at);
  assert.equal(writes.onItsWay(GAP, "text"), undefined);
});

test("the last write of a field is known until it is over", async () => {
  const writes = new PromptWrites();
  const { sent, send } = core();
  const first = writes.inTurn(ask({ text: "one" }), LONG, send("one"));
  const second = writes.inTurn(ask({ text: "two" }), LONG, send("two"));
  sent[0]?.answer();
  await first;
  await settled();
  assert.equal(writes.last(GAP, "text")?.value, "two");
  assert.equal(writes.last(GAP, "negative"), undefined);
  sent[1]?.answer();
  await second;
  await settled();
  assert.equal(writes.last(GAP, "text"), undefined);
});
