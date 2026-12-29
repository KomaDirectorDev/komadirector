// What the UI caches for one project, and whose it is. The order that went wrong is played on a real
// query cache: the project changes while a read is on its way, that read is replaced, and it still runs on.
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { type AssistantStatus, applyChanged, needsAssistantRefresh, newerStatus } from "../../src/assistant/model.ts";
import { MissedEntries, type ReadFor, ifReadFor, needsReadAfterWrite, readAssistantFor, readForScope, rereadStored, takesEntry } from "../../src/core/readFor.ts";

const status = (fields: Partial<AssistantStatus> = {}): AssistantStatus => ({
  state: "stopped",
  message: "",
  command: [],
  agent: null,
  mode: "manual",
  autoApprove: false,
  requestedMode: null,
  modeRevision: 0,
  revision: 0,
  threadInstance: 0,
  coreInstance: "core-1",
  agentOptions: [],
  imagePrompts: false,
  threadId: null,
  usage: null,
  entries: [],
  ...fields,
});
const tick = () => new Promise((resolve) => setTimeout(resolve, 5));

/** Reads the test answers one by one, in any order. */
function heldReads<T>() {
  const answers: ((value: T) => void)[] = [];
  return { answers, read: () => new Promise<T>((resolve) => answers.push(resolve)) };
}

describe("values cached for one project", () => {
  test("a replaced read that runs on never makes the last project's status the new one's", async (t) => {
    const client = new QueryClient();
    t.after(() => client.clear());
    const key = ["assistant"];
    let opening = "A";
    const { answers, read } = heldReads<AssistantStatus>();
    const observer = new QueryObserver<ReadFor<AssistantStatus>>(client, {
      queryKey: key,
      queryFn: () => readAssistantFor(() => opening, read, () => client.getQueryData(key)),
    });
    t.after(observer.subscribe(() => undefined));
    const shown = () => ifReadFor(observer.getCurrentResult().data, opening);
    answers[0]!(status({ mode: "auto", threadId: "t-a", revision: 5 }));
    await tick();
    assert.equal(shown()?.mode, "auto");

    void client.invalidateQueries({ queryKey: key }); // a read made while A is still on screen
    opening = "B";
    void client.invalidateQueries({ queryKey: key }); // B is on screen: this read replaces it
    assert.equal(answers.length, 3);
    answers[1]!(status({ revision: 6 })); // the replaced read answers late, and reads again for B
    await tick();
    assert.equal(answers.length, 4);
    answers[3]!(status({ revision: 6 })); // and is done before the read that counts
    await tick();
    assert.equal(shown(), undefined, "A's status is not shown as B's");
    answers[2]!(status({ revision: 6 }));
    await tick();
    assert.deepEqual([shown()?.mode, shown()?.threadId], ["manual", null]);
  });

  test("the last project's settings are not the new one's either, so its Auto is not shown", async (t) => {
    const client = new QueryClient();
    t.after(() => client.clear());
    const key = ["settings"];
    let session: string | null = "A";
    const { answers, read } = heldReads<{ mode: string }>();
    const observer = new QueryObserver<ReadFor<{ mode: string }>>(client, { queryKey: key, queryFn: () => readForScope(() => session, read) });
    t.after(observer.subscribe(() => undefined));
    const shown = () => ifReadFor(observer.getCurrentResult().data, session)?.mode;
    answers[0]!({ mode: "auto" });
    await tick();
    assert.equal(shown(), "auto");
    void client.invalidateQueries({ queryKey: key });
    session = null; // Close
    void client.invalidateQueries({ queryKey: key });
    answers[1]!({ mode: "manual" });
    await tick();
    answers[3]!({ mode: "manual" });
    await tick();
    assert.equal(shown(), undefined);
    answers[2]!({ mode: "manual" });
    await tick();
    assert.equal(shown(), "manual");
  });

  test("a read keeps a newer cached status of its own project, never one of another", async () => {
    const cached = { ...status({ mode: "auto", revision: 9 }), readFor: "A" };
    const fresh = status({ revision: 7 });
    assert.equal(await readAssistantFor(() => "A", async () => fresh, () => cached), cached);
    assert.deepEqual(await readAssistantFor(() => "B", async () => fresh, () => cached), { ...fresh, readFor: "B" });
    const started = { ...fresh, readFor: "B" };
    assert.equal(newerStatus(cached, started), started, "a start answer for B");
  });

  test("an event of the project on screen never adds to the last project's transcript", () => {
    const entry = { id: "e1" } as AssistantStatus["entries"][number];
    const last = { ...status({ entries: [entry], revision: 5 }), readFor: "A" };
    const { entries: none, ...changed } = status({ state: "ready", threadId: "t-b", revision: 8 });
    assert.equal(none.length, 0);
    const event = { type: "assistant.changed", opening: "B", assistant: changed } as const;
    assert.equal(applyChanged(last, changed).entries.length, 1, "a patch would carry A's entries over");
    assert.equal(needsAssistantRefresh(last, "B", event), true, "so it is read again");
    assert.equal(needsAssistantRefresh({ ...last, readFor: "B" }, "B", event), false);
    assert.equal(needsAssistantRefresh({ ...last, readFor: "none" }, null, { ...event, opening: "none" }), false, "no project open");
  });
});

/** A cached read as `useCoreEvents` watches it: every stored answer goes through `rereadStored`. */
function watched(t: { after: (fn: () => void) => void }, first: string) {
  const client = new QueryClient();
  const key = ["core", "http://core", "assistant"];
  const shown = { opening: first };
  const missed = new MissedEntries();
  const { answers, read } = heldReads<{ entries: string[] }>();
  const patch = (entry: string, opening: string | undefined) => {
    if (!takesEntry(client.getQueryData(key), opening, shown.opening, missed)) return;
    client.setQueryData<ReadFor<{ entries: string[] }>>(key, (s) => (s ? { ...s, entries: [...s.entries, entry] } : s));
  };
  const stopWatching = client.getQueryCache().subscribe((event) => {
    if (event.type !== "updated" || event.action.type !== "success" || event.action.manual) return;
    rereadStored(client, event.query.queryHash, [{ key, scope: shown.opening, missed }]);
  });
  // The scope is the caller's here, as in the few promise steps after `readForScope` checked it.
  const observer = new QueryObserver<ReadFor<{ entries: string[] }>>(client, {
    queryKey: key,
    queryFn: async () => {
      const readFor = shown.opening;
      return { ...(await read()), readFor };
    },
  });
  const stop = observer.subscribe(() => undefined);
  t.after(() => { stop(); stopWatching(); client.clear(); });
  return { client, key, shown, answers, patch, entries: () => ifReadFor(observer.getCurrentResult().data, shown.opening)?.entries };
}

describe("reading again after a stored answer", () => {
  test("an answer stored for a project no longer on screen is read again, once", async (t) => {
    const { shown, answers, entries } = watched(t, "unknown");
    shown.opening = "A"; // arrives while the first read is on its way: a refetch would only join it
    answers[0]!({ entries: ["for unknown"] });
    await tick();
    assert.deepEqual([answers.length, entries()], [2, undefined]);
    answers[1]!({ entries: ["for A"] });
    await tick();
    assert.deepEqual([answers.length, entries()], [2, ["for A"]]);
  });

  test("entries that overtake the new project's status are read after it, with one more read however many", async (t) => {
    const { client, key, shown, answers, patch, entries } = watched(t, "A");
    answers[0]!({ entries: ["a1"] });
    await tick();
    shown.opening = "B";
    void client.invalidateQueries({ queryKey: key });
    // The core made this answer before the approval card; the card's events arrive first.
    for (const chunk of ["b1", "b1", "b1"]) patch(chunk, "B");
    assert.equal(answers.length, 2, "no read per entry");
    answers[1]!({ entries: [] });
    await tick();
    assert.equal(answers.length, 3);
    patch("b2", "B"); // B's status is cached now: taken at once, and nothing to read again for
    assert.deepEqual(entries(), ["b2"]);
    answers[2]!({ entries: ["b1", "b2"] });
    await tick();
    assert.deepEqual([answers.length, entries()], [3, ["b1", "b2"]]);
  });

  test("the same before any status is cached, as when the page loads during a turn", async (t) => {
    const { answers, patch, entries } = watched(t, "A");
    patch("a1", "A");
    answers[0]!({ entries: [] });
    await tick();
    answers[1]!({ entries: ["a1"] });
    await tick();
    assert.deepEqual([answers.length, entries()], [2, ["a1"]]);
  });

  test("an entry of an opening not on screen is dropped and causes no read", async (t) => {
    const { answers, patch, entries } = watched(t, "A");
    answers[0]!({ entries: ["a1"] });
    await tick();
    patch("b1", "B");
    patch("a2", undefined); // an older core names no opening
    await tick();
    assert.deepEqual([answers.length, entries()], [1, ["a1", "a2"]]);
  });

  test("a settings write reads again when the last project's settings are still cached", () => {
    const cached = { readFor: "A" };
    assert.equal(needsReadAfterWrite(undefined, "A", false), true);
    assert.equal(needsReadAfterWrite(cached, "A", true), false);
    assert.equal(needsReadAfterWrite(cached, "B", true), true, "the mode, chosen in B before B's settings were read");
    assert.equal(needsReadAfterWrite(cached, "B", false), false, "other settings belong to no project");
  });
});
