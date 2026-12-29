// The hand-over of stored secrets to the core, also while the store cannot be read.
import assert from "node:assert/strict";
import { test } from "node:test";
import { SecretsHandOver, handOverSecrets, secretsStatus } from "../src/index.ts";

const core = { baseUrl: "http://127.0.0.1:1", token: "t" };
const settled = () => new Promise((resolve) => setImmediate(resolve));

/** A core that keeps the bodies it was sent and answers with `status`. */
function fakeCore(status = 200) {
  const sent: unknown[] = [];
  const answer = ((_url: string, init: RequestInit) => {
    sent.push(JSON.parse(init.body as string));
    return Promise.resolve(new Response("{}", { status }));
  }) as typeof fetch;
  return { sent, answer };
}

test("a store that cannot be read sends nothing, and the core gets the secrets later", async () => {
  const { sent, answer } = fakeCore();
  const waiting: (() => void)[] = [];
  let readable = false;
  const values = () => (readable ? Promise.resolve({ GEMINI_API_KEY: "k" }) : Promise.reject(new Error("unread")));
  const handOver = new SecretsHandOver(values, answer, (action) => waiting.push(action));

  await handOver.coreReady(core); // never throws
  await assert.rejects(handOver.sync(), /unread/);
  waiting.shift()!();
  await settled();
  assert.deepEqual(sent, [], "an unread store was sent as an empty one");
  assert.equal(waiting.length, 1, "it tries again");
  readable = true;
  waiting.shift()!();
  await settled();
  assert.deepEqual(sent, [{ GEMINI_API_KEY: "k", KOMADIRECTOR_COMFYUI_TOKEN: null }]);
  assert.equal(waiting.length, 0);
});

test("a core that is gone before the store can be read is left alone", async () => {
  const { sent, answer } = fakeCore();
  const waiting: (() => void)[] = [];
  const handOver = new SecretsHandOver(() => Promise.reject(new Error("unread")), answer, (action) => waiting.push(action));
  await handOver.coreReady(core);
  handOver.coreGone();
  waiting.shift()!();
  await settled();
  assert.deepEqual([sent.length, waiting.length], [0, 0]);
});

/** A store whose reads each wait for the test: `reads.shift()!()` lets the oldest one answer. */
function slowStore() {
  const reads: (() => void)[] = [];
  const values = () => new Promise<{ GEMINI_API_KEY: string }>((resolve) => { reads.push(() => resolve({ GEMINI_API_KEY: "k" })); });
  return { reads, values };
}

for (const read of ["first", "second"] as const) {
  test(`a core that ends during the ${read} read of its start gets nothing`, async () => {
    const { sent, answer } = fakeCore();
    const { reads, values } = slowStore();
    const handOver = new SecretsHandOver(values, answer);
    const ready = handOver.coreReady(core);
    await settled();
    if (read === "second") {
      reads.shift()!();
      await settled();
    }
    handOver.coreGone();
    assert.equal(reads.length, 1);
    reads.shift()!();
    await ready;
    assert.deepEqual([sent.length, reads.length], [0, 0]);
  });
}

test("a hand-over belongs to the launch it was asked for, also at the same address", async () => {
  const { sent, answer } = fakeCore();
  const { reads, values } = slowStore();
  const handOver = new SecretsHandOver(values, answer);
  void handOver.coreReady(core);
  await settled();
  const reading = handOver.sync(); // its read is under way when the core ends
  const queued = handOver.sync(); // and this one waits behind it
  await settled();
  handOver.coreGone();
  const next = handOver.coreReady(core);
  while (reads.length > 0) {
    reads.shift()!();
    await settled();
  }
  await Promise.all([reading, queued, next]);
  assert.equal(sent.length, 1, "only the new launch's own hand-over is sent");
});

test("nothing stored sends nothing at start; a refusal names no value", async () => {
  const { sent, answer } = fakeCore(500);
  await new SecretsHandOver(() => ({}), answer).coreReady(core);
  assert.deepEqual(sent, []);
  await assert.rejects(handOverSecrets(core, { GEMINI_API_KEY: "secret-value" }, answer), (e: Error) => /HTTP 500/.test(e.message) && !e.message.includes("secret-value"));
  assert.equal(secretsStatus(true, ["GEMINI_API_KEY"]).secrets.GEMINI_API_KEY.set, true);
});
