// Requests to the local core must not pause when the browser reports offline, and must not replay or refetch
// when the network returns.
import { MutationObserver, onlineManager, QueryClient, QueryObserver } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { createAppQueryClient } from "../../src/core/queryClient.ts";
import { settleProjectEdits } from "../../src/frame/saveCheck.ts";

const tick = (ms = 20) => new Promise((resolve) => setTimeout(resolve, ms));

describe("createAppQueryClient offline behaviour", () => {
  afterEach(() => {
    onlineManager.setOnline(true);
  });

  test("without networkMode always (control), offline pauses queries, mutations, and Save", async (t) => {
    const client = new QueryClient({
      defaultOptions: { queries: { refetchOnWindowFocus: false, retry: 1, staleTime: Infinity } },
    });
    client.mount();
    t.after(() => {
      client.unmount();
      client.clear();
    });

    onlineManager.setOnline(false);

    let reads = 0;
    const query = new QueryObserver(client, {
      queryKey: ["control-read"],
      queryFn: async () => {
        reads += 1;
        return "loaded";
      },
    });
    const stopQuery = query.subscribe(() => {});
    t.after(stopQuery);

    let writes = 0;
    const mutation = new MutationObserver<string, Error, { opening: string }>(client, {
      mutationFn: async () => {
        writes += 1;
        return "saved";
      },
    });
    const pendingWrite = mutation.mutate({ opening: "o1" });
    await tick();

    assert.equal(reads, 0, "default online mode pauses new queries while offline");
    assert.equal(query.getCurrentResult().fetchStatus, "paused");
    assert.equal(writes, 0, "default online mode pauses mutations while offline");
    assert.equal(mutation.getCurrentResult().isPaused, true);

    // Save (no timeout) stays pending on the paused mutation until the browser comes back online.
    let saveSettled = false;
    const savePromise = settleProjectEdits({
      mutations: client.getMutationCache(),
      opening: "o1",
      openingNow: () => "o1",
      onOpeningChange: () => () => {},
    }).then((outcome) => {
      saveSettled = true;
      return outcome;
    });
    await tick(50);
    assert.equal(saveSettled, false, "Save stays pending while the mutation is paused offline");

    // Coming back online flushes both paused requests and lets Save finish.
    onlineManager.setOnline(true);
    await pendingWrite;
    assert.deepEqual(await savePromise, { kind: "done", unapplied: [] });
    await tick();
    assert.equal(reads, 1);
    assert.equal(writes, 1);
  });

  test("queries and mutations run while offline and are not sent twice on reconnect", async (t) => {
    const client = createAppQueryClient();
    client.mount();
    t.after(() => {
      client.unmount();
      client.clear();
    });

    onlineManager.setOnline(false);

    let reads = 0;
    const query = new QueryObserver(client, {
      queryKey: ["local-read"],
      queryFn: async () => {
        reads += 1;
        return "connections";
      },
    });
    const stopQuery = query.subscribe(() => {});
    t.after(stopQuery);

    let writes = 0;
    const mutation = new MutationObserver<string, Error, { opening: string }>(client, {
      mutationFn: async () => {
        writes += 1;
        return "saved";
      },
    });
    const pendingWrite = mutation.mutate({ opening: "o1" });
    await tick();

    assert.equal(mutation.getCurrentResult().isPaused, false, "mutation must not pause while offline");
    assert.equal(writes, 1, "mutation runs immediately while offline");
    const saved = await Promise.race([
      pendingWrite,
      tick(200).then(() => {
        throw new Error("mutation did not settle while offline");
      }),
    ]);

    assert.equal(saved, "saved");
    assert.equal(reads, 1, "unloaded query runs immediately while offline");
    assert.equal(query.getCurrentResult().data, "connections");

    // Save settles cleanly while offline.
    const outcome = await settleProjectEdits({
      mutations: client.getMutationCache(),
      opening: "o1",
      openingNow: () => "o1",
      onOpeningChange: () => () => {},
    });
    assert.deepEqual(outcome, { kind: "done", unapplied: [] });

    // Coming back online does not resend the mutation or refetch the query.
    onlineManager.setOnline(true);
    await tick();
    assert.equal(reads, 1, "query must not refetch on reconnect");
    assert.equal(writes, 1, "mutation must not be sent twice on reconnect");
  });

  test("a stale query does not refetch on reconnect", async (t) => {
    const client = createAppQueryClient();
    client.mount();
    t.after(() => {
      client.unmount();
      client.clear();
    });

    let reads = 0;
    const query = new QueryObserver(client, {
      queryKey: ["stale-local-read"],
      staleTime: 0,
      queryFn: async () => {
        reads += 1;
        return `v${reads}`;
      },
    });
    const stopQuery = query.subscribe(() => {});
    t.after(stopQuery);
    await tick();
    assert.equal(reads, 1);

    onlineManager.setOnline(false);
    await tick();
    onlineManager.setOnline(true);
    await tick();
    assert.equal(reads, 1, "staleTime: 0 query must still not refetch on reconnect");
  });

  test("query retry runs while offline instead of pausing for reconnect", async (t) => {
    const client = createAppQueryClient();
    client.mount();
    t.after(() => {
      client.unmount();
      client.clear();
    });

    onlineManager.setOnline(false);

    let attempts = 0;
    const query = new QueryObserver(client, {
      queryKey: ["retry-local-read"],
      retryDelay: 5,
      queryFn: async () => {
        attempts += 1;
        if (attempts === 1) throw new Error("transient");
        return "ok";
      },
    });
    const stopQuery = query.subscribe(() => {});
    t.after(stopQuery);

    for (let i = 0; i < 40 && query.getCurrentResult().data !== "ok"; i += 1) await tick(10);
    assert.equal(attempts, 2, "retry: 1 runs while offline");
    assert.equal(query.getCurrentResult().data, "ok");
  });
});

describe("a change during a first read", () => {
  /** A read the test answers itself, and what is shown of it. */
  function heldRead(t: { after: (fn: () => void) => void }) {
    const client = createAppQueryClient();
    const key = ["core", "http://core", "project"];
    const answers: { resolve: (value: string) => void; reject: (error: Error) => void }[] = [];
    const observer = new QueryObserver<string>(client, {
      queryKey: key,
      retry: false,
      queryFn: () => new Promise<string>((resolve, reject) => answers.push({ resolve, reject })),
    });
    const stop = observer.subscribe(() => {});
    t.after(() => {
      stop();
      client.clear();
    });
    return { client, answers, changed: () => void client.invalidateQueries({ queryKey: key.slice(0, 2) }), shown: () => observer.getCurrentResult().data };
  }

  test("an answer from before the change is read once more, however many changes came", async (t) => {
    const { answers, changed, shown } = heldRead(t);
    changed(); // `hello`
    changed(); // the change
    changed();
    assert.equal(answers.length, 1, "no read per change: they join the first read");
    answers[0]!.resolve("before the change");
    await tick();
    assert.deepEqual([answers.length, shown()], [2, "before the change"]);
    answers[1]!.resolve("after the change");
    await tick();
    assert.deepEqual([answers.length, shown()], [2, "after the change"]);
  });

  test("a change during that second read replaces it, and its late answer is not shown", async (t) => {
    const { answers, changed, shown } = heldRead(t);
    changed();
    answers[0]!.resolve("v1");
    await tick();
    changed();
    assert.equal(answers.length, 3);
    answers[2]!.resolve("v3");
    await tick();
    answers[1]!.resolve("v2");
    await tick();
    assert.deepEqual([answers.length, shown()], [3, "v3"]);
  });

  test("a first read that fails is made once more for the change, and a change during that one counts too", async (t) => {
    const { answers, changed, shown } = heldRead(t);
    changed();
    answers[0]!.reject(new Error("no answer"));
    await tick();
    assert.equal(answers.length, 2);
    changed(); // the query is still marked invalid from the failure
    answers[1]!.resolve("before the change");
    await tick();
    answers[2]!.resolve("after the change");
    await tick();
    assert.deepEqual([answers.length, shown()], [3, "after the change"]);
  });

  test("without a change, or when the answer is already being read again, no read is added", async (t) => {
    const quiet = heldRead(t);
    quiet.answers[0]!.resolve("v1");
    await tick();
    assert.equal(quiet.answers.length, 1);

    const busy = heldRead(t);
    const stop = busy.client.getQueryCache().subscribe((event) => {
      if (event.type === "updated" && event.action.type === "success" && busy.answers.length === 1) busy.changed();
    });
    t.after(stop);
    busy.changed();
    busy.answers[0]!.resolve("v1");
    await tick();
    assert.equal(busy.answers.length, 2);
  });
});
