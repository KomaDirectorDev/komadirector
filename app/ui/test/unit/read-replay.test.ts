// Events that patch a cached read are not lost when they come during a read of it.
import { QueryObserver } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import type { AssistantEntry, AssistantStatus } from "../../src/assistant/model.ts";
import { createAppQueryClient } from "../../src/core/queryClient.ts";
import { type AssistantEvent, ReadReplay, replayAssistant } from "../../src/core/readReplay.ts";
import { type Job, type JobList, removeJobs, upsert } from "../../src/jobs/model.ts";

const tick = () => new Promise((resolve) => setTimeout(resolve, 5));
const job = (id: string, state: Job["state"]) => ({ id, state }) as Job;

/** The job list as `useJobs` reads it and `useCoreEvents` patches it; the test answers the reads. */
function jobList(t: { after: (fn: () => void) => void }) {
  const client = createAppQueryClient();
  const key = ["core", "http://core", "jobs"];
  const replay = new ReadReplay<(list: JobList) => JobList>();
  const answers: ((list: JobList) => void)[] = [];
  const observer = new QueryObserver<JobList>(client, {
    queryKey: key,
    queryFn: () =>
      replay.during(() => new Promise<JobList>((resolve) => answers.push(resolve)), (list, patches) => patches.reduce((l, patch) => patch(l), list)),
  });
  const stop = observer.subscribe(() => undefined);
  t.after(() => { stop(); client.clear(); });
  return {
    answers,
    reread: () => void client.invalidateQueries({ queryKey: key }),
    patch: (patch: (list: JobList) => JobList) => {
      replay.note(patch);
      client.setQueryData<JobList>(key, (list) => (list ? patch(list) : list));
    },
    shown: () => observer.getCurrentResult().data?.jobs.map((j) => `${j.id} ${j.state}`),
  };
}

describe("job events during a read", () => {
  test("the first read's older answer gets them, however many, without another read", async (t) => {
    const { answers, patch, shown } = jobList(t);
    patch((l) => upsert(l, job("j1", "queued")));
    patch((l) => upsert(l, job("j1", "running")));
    patch((l) => upsert(l, job("j1", "succeeded")));
    answers[0]!({ jobs: [], paused: false });
    await tick();
    assert.deepEqual([answers.length, shown()], [1, ["j1 succeeded"]]);
  });

  test("a later read's older answer does not undo them", async (t) => {
    const { answers, reread, patch, shown } = jobList(t);
    answers[0]!({ jobs: [job("j1", "running"), job("j2", "succeeded")], paused: false });
    await tick();
    reread();
    patch((l) => upsert(l, job("j1", "succeeded")));
    patch((l) => removeJobs(l, ["j2"]));
    assert.deepEqual(shown(), ["j1 succeeded"]);
    answers[1]!({ jobs: [job("j1", "running"), job("j2", "succeeded")], paused: false });
    await tick();
    assert.deepEqual([answers.length, shown()], [2, ["j1 succeeded"]]);
  });

  test("events from before a read, or after a failed one, are not kept for the next", async () => {
    const replay = new ReadReplay<string>();
    const read = () => replay.during(async () => [] as string[], (answer, events) => [...answer, ...events]);
    replay.note("before");
    assert.deepEqual(await read(), []);
    await assert.rejects(replay.during(() => { replay.note("lost with it"); return Promise.reject<string[]>(new Error("no answer")); }, (answer) => answer));
    assert.deepEqual(await read(), []);
  });
});

describe("assistant events during a read", () => {
  const status = (fields: Partial<AssistantStatus>) => ({ state: "busy", threadId: "t", coreInstance: "core-1", revision: 5, entries: [], ...fields }) as AssistantStatus;
  const entry = (id: string, text = "") => ({ id, text }) as AssistantEntry;
  const said = (id: string, opening: string | undefined = "A", text = ""): AssistantEvent => ({ type: "assistant.entry", entry: entry(id, text), ...(opening && { opening }) });
  const changed = (fields: Partial<AssistantStatus>): AssistantEvent => {
    const { entries: none, ...view } = status(fields);
    assert.equal(none.length, 0);
    return { type: "assistant.changed", opening: "A", assistant: view };
  };
  const ids = (s: AssistantStatus) => s.entries.map((e) => e.id);

  test("an entry and a status newer than the answer are applied, and the transcript stays", () => {
    const shown = replayAssistant(status({ entries: [entry("a", "old")] }), [said("a", "A", "new"), changed({ state: "ready", revision: 6 }), said("b")], "A");
    assert.deepEqual([shown.state, shown.revision, ids(shown), shown.entries[0]?.text], ["ready", 6, ["a", "b"], "new"]);
  });

  test("what the answer already holds is not applied again: a replaced thread's entry does not come back", () => {
    const answer = status({ threadId: "t2", revision: 7, entries: [entry("n1")] });
    const shown = replayAssistant(answer, [said("old"), changed({ state: "starting", threadId: null, revision: 6 }), changed({ revision: 7 }), said("n2")], "A");
    assert.deepEqual([shown.threadId, ids(shown)], ["t2", ["n1", "n2"]]);
  });

  test("a decided approval is not asked again by its older pending event, and a decision still lands", () => {
    const card = (id: string, state: string) => ({ id, kind: "approval", text: "", status: state }) as AssistantEntry;
    const event = (id: string, state: string): AssistantEvent => ({ type: "assistant.entry", opening: "A", entry: card(id, state) });
    const states = (s: AssistantStatus) => s.entries.map((e) => `${e.id} ${e.status}`);
    for (const decided of ["allowed", "always", "denied", "cancelled", "outdated"]) {
      assert.deepEqual(states(replayAssistant(status({ entries: [card("a", decided)] }), [event("a", "pending")], "A")), [`a ${decided}`]);
    }
    const answer = status({ entries: [card("a", "pending")] });
    assert.deepEqual(states(replayAssistant(answer, [event("a", "pending"), event("a", "denied"), event("b", "pending")], "A")), ["a denied", "b pending"]);
  });

  test("events of another opening are left out", () => {
    const answer = status({ entries: [entry("a")] });
    assert.equal(replayAssistant(answer, [said("b", "B")], "A"), answer);
  });
});
