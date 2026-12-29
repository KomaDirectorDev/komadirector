// Initial /health retry with bounded backoff and startup gate actions.
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  HEALTH_RETRY_DELAYS_MS,
  checkHealthWithRetry,
  coreGateActions,
  isTransientHealthError,
  waitWithSignal,
} from "../../src/core/healthRetry.ts";

test("isTransientHealthError classifies network/5xx errors as transient and 4xx as non-transient", () => {
  assert.equal(isTransientHealthError({ status: 0, message: "Failed to fetch" }), true);
  assert.equal(isTransientHealthError({ status: 408 }), true);
  assert.equal(isTransientHealthError({ status: 429 }), true);
  assert.equal(isTransientHealthError({ status: 500 }), true);
  assert.equal(isTransientHealthError({ status: 503 }), true);
  assert.equal(isTransientHealthError(new TypeError("Failed to fetch")), true);

  assert.equal(isTransientHealthError({ status: 401 }), false);
  assert.equal(isTransientHealthError({ status: 403 }), false);
  assert.equal(isTransientHealthError({ status: 404 }), false);
  assert.equal(isTransientHealthError("plain string"), false);
  assert.equal(isTransientHealthError(null), false);
});

test("checkHealthWithRetry retries transient failures with backoff and returns once healthy", async () => {
  const slept: number[] = [];
  const retries: Array<{ attempt: number; delayMs: number }> = [];
  let calls = 0;

  const result = await checkHealthWithRetry(
    async () => {
      calls += 1;
      if (calls <= 2) throw Object.assign(new Error("Failed to fetch"), { status: 0 });
      return { apiVersion: "1" };
    },
    {
      sleep: async (ms) => {
        slept.push(ms);
      },
      onRetry: (attempt, delayMs) => {
        retries.push({ attempt, delayMs });
      },
    },
  );

  assert.deepEqual(result, { apiVersion: "1" });
  assert.equal(calls, 3);
  assert.deepEqual(slept, HEALTH_RETRY_DELAYS_MS.slice(0, 2));
  assert.deepEqual(retries, [
    { attempt: 1, delayMs: HEALTH_RETRY_DELAYS_MS[0] },
    { attempt: 2, delayMs: HEALTH_RETRY_DELAYS_MS[1] },
  ]);
});

test("checkHealthWithRetry bounds retries and rethrows the last transient error", async () => {
  const slept: number[] = [];
  let calls = 0;

  await assert.rejects(
    checkHealthWithRetry(
      async () => {
        calls += 1;
        throw Object.assign(new Error(`attempt ${calls}`), { status: 0 });
      },
      {
        delaysMs: [10, 20, 40],
        sleep: async (ms) => {
          slept.push(ms);
        },
      },
    ),
    /attempt 4/,
  );

  assert.equal(calls, 4);
  assert.deepEqual(slept, [10, 20, 40]);
});

test("checkHealthWithRetry does not retry non-transient HTTP errors", async () => {
  let calls = 0;
  const slept: number[] = [];

  await assert.rejects(
    checkHealthWithRetry(
      async () => {
        calls += 1;
        throw Object.assign(new Error("Unauthorized"), { status: 401 });
      },
      {
        sleep: async (ms) => {
          slept.push(ms);
        },
      },
    ),
    /Unauthorized/,
  );

  assert.equal(calls, 1);
  assert.deepEqual(slept, []);
});

test("checkHealthWithRetry and waitWithSignal stop promptly when aborted", async () => {
  const alreadyAborted = new AbortController();
  alreadyAborted.abort();
  await assert.rejects(waitWithSignal(50, alreadyAborted.signal), { name: "AbortError" });
  await assert.rejects(
    checkHealthWithRetry(async () => "ok", { signal: alreadyAborted.signal }),
    { name: "AbortError" },
  );

  // Normal short timer completes cleanly.
  await waitWithSignal(1);

  // Aborting mid-sleep rejects immediately without running another probe.
  const controller = new AbortController();
  let calls = 0;
  const pending = checkHealthWithRetry(
    async () => {
      calls += 1;
      throw new TypeError("Failed to fetch");
    },
    {
      delaysMs: [5_000],
      signal: controller.signal,
      onRetry: () => {
        controller.abort();
      },
    },
  );
  await assert.rejects(pending, { name: "AbortError" });
  assert.equal(calls, 1);

  // Aborting while a probe is in flight does not retry.
  const midProbe = new AbortController();
  let probeCalls = 0;
  await assert.rejects(
    checkHealthWithRetry(
      async () => {
        probeCalls += 1;
        midProbe.abort();
        throw new TypeError("Aborted");
      },
      { signal: midProbe.signal },
    ),
    /Aborted/,
  );
  assert.equal(probeCalls, 1);
});

test("coreGateActions offers Reconnect and Restart core whenever health failed, even when shell is ready", () => {
  assert.deepEqual(coreGateActions("ready", null), { canReconnect: false, canRestart: false });
  assert.deepEqual(coreGateActions("starting", null), { canReconnect: false, canRestart: false });
  assert.deepEqual(coreGateActions("ready", "Failed to fetch"), { canReconnect: true, canRestart: true });
  assert.deepEqual(coreGateActions("failed", null), { canReconnect: false, canRestart: true });
  assert.deepEqual(coreGateActions("stopped", null), { canReconnect: false, canRestart: true });
  assert.deepEqual(coreGateActions(undefined, "Failed to fetch"), { canReconnect: true, canRestart: true });
});
