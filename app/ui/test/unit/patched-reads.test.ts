// The job list and the assistant as the app reads and patches them (`useCoreEvents`, `useJobs`, `useAssistant`):
// what an event changes during a read stays, whichever arrives first.
import type { CoreEvent } from "@komadirector/core-client";
import { QueryObserver } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import type { AssistantEntry, AssistantStatus } from "../../src/assistant/model.ts";
import { PatchedReads } from "../../src/core/patchedReads.ts";
import { createAppQueryClient } from "../../src/core/queryClient.ts";
import type { ReadFor } from "../../src/core/readFor.ts";
import { type Job, type JobList, removeJobs, upsert } from "../../src/jobs/model.ts";

const tick = () => new Promise((resolve) => setTimeout(resolve, 5));
const keys = { project: ["core", "c", "project"], jobs: ["core", "c", "jobs"], assistant: ["core", "c", "assistant"] };
const untitled = { opening: "A", session: "A", revision: 1, untitled: true, hasContent: false };
const job = (id: string, state: Job["state"]) => ({ id, state }) as Job;
const status = (fields: Partial<AssistantStatus> = {}) => ({ state: "busy", threadId: "t", threadInstance: 1, coreInstance: "core-1", revision: 5, entries: [], ...fields }) as AssistantStatus;
const entry = (id: string, kind: AssistantEntry["kind"] = "agent") => ({ id, kind, text: "", status: "" }) as AssistantEntry;
const said = (id: string, kind?: AssistantEntry["kind"], opening = "A"): Extract<CoreEvent, { type: "assistant.entry" }> => ({ type: "assistant.entry", opening, entry: entry(id, kind) });

/** A core's reads, each answered by the test, with `project` on screen (undefined: its first read has not answered). */
function setup(t: { after: (fn: () => void) => void }, project?: typeof untitled) {
  const client = createAppQueryClient();
  t.after(() => client.clear());
  if (project) client.setQueryData(keys.project, project);
  const reads = new PatchedReads(client, keys);
  /** Watches `queryKey`; `read` gets the function that waits for the test's next answer. */
  function watch<A, D>(queryKey: string[], read: (answer: () => Promise<A>) => Promise<D>) {
    const answers: ((value: A | Promise<A>) => void)[] = [];
    const observer = new QueryObserver<D>(client, { queryKey, retry: false, queryFn: () => read(() => new Promise<A>((resolve) => answers.push(resolve))) });
    t.after(observer.subscribe(() => undefined));
    return { answers, reread: () => void client.invalidateQueries({ queryKey }), shown: () => observer.getCurrentResult().data };
  }
  return {
    reads,
    jobs: () => watch<JobList, JobList>(keys.jobs, (answer) => reads.readJobs(answer)),
    assistant: () => watch<AssistantStatus, ReadFor<AssistantStatus>>(keys.assistant, (answer) => reads.readAssistant(answer)),
    project: () => watch<typeof untitled, typeof untitled>(keys.project, (answer) => answer()),
  };
}

describe("events during a read, as the app is wired", () => {
  test("a job that ends, and one that is cleared, during a later read stay so", async (t) => {
    const { reads, jobs } = setup(t, untitled);
    const { answers, reread, shown } = jobs();
    const before = { jobs: [job("j1", "running"), job("j2", "succeeded")], paused: false };
    answers[0]!(before);
    await tick();
    reread();
    reads.patchJobs((list) => upsert(list, job("j1", "succeeded")));
    reads.patchJobs((list) => removeJobs(list, ["j2"]));
    answers[1]!(before);
    await tick();
    assert.deepEqual([answers.length, shown()?.jobs], [2, [job("j1", "succeeded")]]);
  });

  test("an entry that comes during a later assistant read stays", async (t) => {
    const { reads, assistant } = setup(t, untitled);
    const { answers, reread, shown } = assistant();
    answers[0]!(status({ entries: [entry("e1")] }));
    await tick();
    reread();
    reads.assistantEntry(said("e2"));
    answers[1]!(status({ entries: [entry("e1")] }));
    await tick();
    assert.deepEqual([answers.length, shown()?.entries.map((e) => e.id)], [2, ["e1", "e2"]]);
  });

  test("a status event before the first answer never shows an empty transcript", async (t) => {
    const { reads, assistant } = setup(t, untitled);
    const { answers, shown } = assistant();
    const { entries: none, ...ready } = status({ state: "ready", revision: 6 });
    assert.equal(none.length, 0);
    reads.assistantChanged({ type: "assistant.changed", opening: "A", assistant: ready });
    assert.equal(shown(), undefined);
    answers[0]!(status({ entries: [entry("e1")] }));
    await tick();
    assert.deepEqual([shown()?.state, shown()?.entries.map((e) => e.id)], ["ready", ["e1"]]);
  });

  test("a status event after a failed first read has the status read again", async (t) => {
    const { reads, assistant } = setup(t, untitled);
    const { answers, shown } = assistant();
    answers[0]!(Promise.reject(new Error("no answer")));
    await tick();
    const { entries: none, ...ready } = status({ state: "ready", revision: 6 });
    assert.equal(none.length, 0);
    reads.assistantChanged({ type: "assistant.changed", opening: "A", assistant: ready });
    assert.equal(answers.length, 2);
    answers[1]!(status({ state: "ready", revision: 6, entries: [entry("e1")] }));
    await tick();
    assert.deepEqual(shown()?.entries.map((e) => e.id), ["e1"]);
  });

  test("a user message during the first assistant read makes an empty untitled project count as work", async (t) => {
    const { reads, assistant, project } = setup(t, untitled);
    const { answers, shown } = project();
    assistant(); // never answered
    assert.equal(answers.length, 0, "the project is on screen, and nothing asks for it");
    reads.assistantEntry(said("e1", "agent"));
    reads.assistantEntry(said("e1", "user", "B"));
    assert.equal(answers.length, 0, "only the user's message, and only of this project");
    reads.assistantEntry(said("e2", "user"));
    assert.equal(answers.length, 1);
    answers[0]!({ ...untitled, hasContent: true });
    await tick();
    assert.equal(shown()?.hasContent, true); // what a quit asks about (`hasUnsavedWork`)
  });

  test("a user message during the project's first read has it read once more", async (t) => {
    const { reads, project } = setup(t);
    const { answers, shown } = project();
    reads.assistantEntry(said("e1", "user"));
    answers[0]!(untitled);
    await tick();
    answers[1]!({ ...untitled, hasContent: true });
    await tick();
    assert.deepEqual([answers.length, shown()?.hasContent], [2, true]);
  });
});

describe("an answer to a job request that comes late", () => {
  const list = (...jobs: Job[]): JobList => ({ jobs, paused: false });
  const states = (shown: JobList | undefined) => shown?.jobs.map((j) => [j.id, j.state]);

  /** A list on screen that was read as `first`. */
  async function shownList(t: { after: (fn: () => void) => void }, first: JobList) {
    const { reads, jobs } = setup(t, untitled);
    const view = jobs();
    view.answers[0]!(first);
    await tick();
    return { reads, ...view };
  }

  test("adds a job the page has not heard of", async (t) => {
    const { reads, shown } = await shownList(t, list());
    reads.jobsAnswered([job("j1", "queued")]);
    assert.deepEqual(states(shown()), [["j1", "queued"]]);
  });

  test("leaves a job that has ended as it is", async (t) => {
    const { reads, shown } = await shownList(t, list());
    reads.jobChanged(job("j1", "succeeded"));
    reads.jobsAnswered([job("j1", "queued")]);
    assert.deepEqual(states(shown()), [["j1", "succeeded"]]);
  });

  test("does not bring back a job that was cleared, in any state, and takes the others", async (t) => {
    const { reads, shown } = await shownList(t, list());
    reads.jobChanged(job("j1", "succeeded"));
    reads.jobsCleared(["j1", "j2"]); // j2: cleared before the page heard of it
    reads.jobsAnswered([job("j1", "queued"), job("j2", "succeeded"), job("j3", "queued")]);
    assert.deepEqual(states(shown()), [["j3", "queued"]]);
  });

  test("does not bring back a job that ended and that a later read does not list", async (t) => {
    const { reads, answers, reread, shown } = await shownList(t, list(job("j1", "failed"))); // known from a read only
    reads.jobChanged(job("j2", "succeeded"));
    reread(); // the event that cleared them was missed while the connection was down
    answers[1]!(list());
    await tick();
    reads.jobsAnswered([job("j1", "queued"), job("j2", "running")]);
    assert.deepEqual(states(shown()), []);
  });

  test("does not put a running job back to queued", async (t) => {
    const { reads, shown } = await shownList(t, list());
    reads.jobChanged(job("j1", "running"));
    reads.jobsAnswered([job("j1", "queued"), job("j2", "queued")]);
    assert.deepEqual(states(shown()), [["j1", "running"], ["j2", "queued"]]);
  });

  test("an event that comes after the job was cleared does not bring it back", async (t) => {
    const { reads, shown } = await shownList(t, list(job("j1", "running")));
    reads.jobsCleared(["j1"]);
    reads.jobChanged(job("j1", "succeeded"));
    assert.deepEqual(states(shown()), []);
  });

  test("shows a job as ended again when its results were saved", async (t) => {
    const { reads, shown } = await shownList(t, list({ ...job("j1", "succeeded"), saveError: "disk full" }));
    reads.jobsAnswered([{ ...job("j1", "succeeded"), saveError: null }]);
    assert.equal(shown()?.jobs[0]?.saveError, null);
  });
});
