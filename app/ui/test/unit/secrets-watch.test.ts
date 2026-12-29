// Settings asks for the secrets' status until the shell can read its file.
import assert from "node:assert/strict";
import { test } from "node:test";
import { ASK_AGAIN_MS, askUntilAnswered } from "../../src/settings/secretsWatch.ts";

const settled = () => new Promise((resolve) => setImmediate(resolve));

/** A shell that fails until `readable`; keeps what was reported. */
function world() {
  const w = { readable: false, asked: 0, errors: 0, answers: [] as string[], stop: () => {} };
  const ask = () => {
    w.asked += 1;
    return w.readable ? Promise.resolve("status") : Promise.reject(new Error("unread"));
  };
  w.stop = askUntilAnswered(ask, (a) => w.answers.push(a), () => { w.errors += 1; });
  return w;
}

test("it asks again after a failure, without the user, until it has the one answer", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const w = world();
  await settled();
  assert.deepEqual([w.asked, w.errors, w.answers.length], [1, 1, 0]);
  t.mock.timers.tick(ASK_AGAIN_MS);
  await settled();
  assert.deepEqual([w.asked, w.errors, w.answers.length], [2, 2, 0]);
  w.readable = true;
  t.mock.timers.tick(ASK_AGAIN_MS);
  await settled();
  assert.deepEqual(w.answers, ["status"]);
  t.mock.timers.tick(ASK_AGAIN_MS * 3);
  await settled();
  assert.equal(w.asked, 3, "it stops asking once it has an answer");
});

test("stopped, it neither asks nor reports", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const failed = world();
  await settled();
  failed.stop();
  t.mock.timers.tick(ASK_AGAIN_MS);
  await settled();
  assert.equal(failed.asked, 1);
  const underWay = world();
  underWay.stop();
  await settled();
  assert.deepEqual([underWay.errors, underWay.answers.length], [0, 0]);
});
