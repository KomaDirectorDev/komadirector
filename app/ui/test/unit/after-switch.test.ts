// What the page asks for by itself is asked for again after a project switch the core refused it for.
import { CoreError } from "@komadirector/core-client";
import { MutationObserver, type QueryClient } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { SWITCH_MUTATION, askAfterSwitch } from "../../src/core/afterSwitch.ts";
import { createAppQueryClient } from "../../src/core/queryClient.ts";

const refusal = (type = "ProjectChangedError") =>
  new CoreError(type, "the open project is being switched; this request was not run", 409);
const tick = (ms = 20) => new Promise((resolve) => setTimeout(resolve, ms));
/** Longer than any test: a wait of this length ends only by what the test does. */
const NEVER = 60_000;

describe("askAfterSwitch", () => {
  const clients: QueryClient[] = [];
  afterEach(() => clients.splice(0).forEach((client) => client.clear()));

  const newClient = () => {
    const client = createAppQueryClient();
    clients.push(client);
    return client;
  };
  /** Starts a switch as New, Open or Close do; `end` answers it. */
  const startSwitch = (client: QueryClient) => {
    let answer!: (error?: Error) => void;
    const held = new Promise<void>((resolve, reject) => (answer = (error) => (error ? reject(error) : resolve())));
    const over = new MutationObserver(client, { mutationKey: SWITCH_MUTATION, mutationFn: () => held }).mutate().catch(() => undefined);
    return { end: (error?: Error) => { answer(error); return over; } };
  };
  /** Refuses with each of `errors` in turn, then answers "ran". */
  const asker = (...errors: Error[]) => {
    const asked = { times: 0, ask: () => { asked.times += 1; const error = errors.shift(); return error ? Promise.reject(error) : Promise.resolve("ran"); } };
    return asked;
  };
  const wanted = () => new AbortController().signal;

  for (const failed of [false, true]) {
    test(`waits for the switch of this page to ${failed ? "fail" : "end"}, not for time`, async () => {
      const client = newClient();
      const { end } = startSwitch(client);
      const asked = asker(refusal());
      const result = askAfterSwitch(client, asked.ask, wanted, { limitMs: NEVER, delaysMs: [0] });
      await tick();
      assert.equal(asked.times, 1, "not while the switch is under way");
      await end(failed ? new Error("no such folder") : undefined);
      assert.equal(await result, "ran");
      assert.equal(asked.times, 2);
    });
  }

  test("a switch that never ends: the reason, without another try", async () => {
    const client = newClient();
    const { end } = startSwitch(client);
    const error = refusal();
    const asked = asker(error);
    await assert.rejects(askAfterSwitch(client, asked.ask, wanted, { limitMs: 10, delaysMs: [0] }), (e) => e === error);
    assert.equal(asked.times, 1);
    await end();
  });

  test("a switch of another client: a bounded number of tries, then the reason", async () => {
    const client = newClient();
    const waits = { limitMs: NEVER, delaysMs: [1, 1, 1] };
    const some = asker(refusal(), refusal(), refusal());
    assert.equal(await askAfterSwitch(client, some.ask, wanted, waits), "ran");
    const last = refusal();
    const all = asker(refusal(), refusal(), refusal(), last, refusal());
    await assert.rejects(askAfterSwitch(client, all.ask, wanted, waits), (e) => e === last);
    assert.equal(all.times, 4);
  });

  test("another failure is not asked for again, also after a switch", async () => {
    const client = newClient();
    for (const error of [refusal("ProjectSavingError"), new Error("no answer")]) {
      const first = asker(error);
      await assert.rejects(askAfterSwitch(client, first.ask, wanted, { limitMs: NEVER, delaysMs: [1, 1] }), (e) => e === error);
      assert.equal(first.times, 1);
      const second = asker(refusal(), error);
      await assert.rejects(askAfterSwitch(client, second.ask, wanted, { limitMs: NEVER, delaysMs: [1, 1] }), (e) => e === error);
      assert.equal(second.times, 2);
    }
  });

  test("not wanted any more, before or during the wait: dropped", async () => {
    const client = newClient();
    const { end } = startSwitch(client);
    const dropped = { name: "AbortError" };
    const before = asker(refusal());
    await assert.rejects(askAfterSwitch(client, before.ask, () => AbortSignal.abort(), { limitMs: NEVER, delaysMs: [0] }), dropped);
    const during = asker(refusal());
    const left = new AbortController();
    const result = askAfterSwitch(client, during.ask, () => left.signal, { limitMs: NEVER, delaysMs: [0] });
    const rejected = assert.rejects(result, dropped);
    await tick();
    left.abort();
    await rejected;
    await end();
    await tick();
    assert.deepEqual([before.times, during.times], [1, 1]);
  });
});
