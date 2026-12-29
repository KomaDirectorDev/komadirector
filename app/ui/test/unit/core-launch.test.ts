// What is kept of a core belongs to that launch of it: the next core can get the same address, and is neither
// shown what was read from the dead one nor given its late answers and events.
import { createCoreClient } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { test } from "node:test";
import type { AssistantStatus } from "../../src/assistant/model.ts";
import { type CoreKey, coreKey, keys, settingKeyOf } from "../../src/core/coreLaunch.ts";
import { PatchedReads } from "../../src/core/patchedReads.ts";
import { createAppQueryClient } from "../../src/core/queryClient.ts";
import { settingWriteWaits, writeSettingInOrder } from "../../src/core/settingWrites.ts";
import type { Job, JobList } from "../../src/jobs/model.ts";

const endpoint = { baseUrl: "http://127.0.0.1:48001", token: "token-of-the-test" };

test("each launch has its own name, which one launch keeps and which tells nothing of the endpoint", () => {
  const dead = createCoreClient(endpoint);
  const next = createCoreClient(endpoint);
  assert.notEqual(coreKey(next), coreKey(dead));
  assert.equal(coreKey(dead), coreKey(dead));
  assert.match(coreKey(next), /^launch-\d+$/);
});

test("a core at the address of a dead one starts empty, and late answers and events do not reach it", async (t) => {
  const queries = createAppQueryClient();
  t.after(() => queries.clear());
  const readsOf = (core: CoreKey) => new PatchedReads(queries, { project: keys.project(core), jobs: keys.jobs(core), assistant: keys.assistant(core) });
  const dead = coreKey(createCoreClient(endpoint));
  const deadReads = readsOf(dead);
  queries.setQueryData(keys.project(dead), { opening: "A", session: "A" });
  queries.setQueryData(keys.settings(dead), { values: { "assistant.mode": "auto" } });
  let answer!: (list: JobList) => void;
  const late = queries.fetchQuery({ queryKey: keys.jobs(dead), queryFn: () => deadReads.readJobs(() => new Promise<JobList>((resolve) => (answer = resolve))) });

  const next = coreKey(createCoreClient(endpoint));
  assert.equal(queries.getQueryData(keys.project(next)), undefined);
  assert.equal(queries.getQueryData(keys.settings(next)), undefined);
  const own: JobList = { jobs: [{ id: "own", state: "running" } as Job], paused: false };
  const status = { state: "ready", threadId: "t", entries: [], readFor: "B" } as unknown as AssistantStatus;
  queries.setQueryData(keys.jobs(next), own);
  queries.setQueryData(keys.assistant(next), status);

  answer({ jobs: [{ id: "dead", state: "running" } as Job], paused: true });
  await late;
  deadReads.patchJobs((list) => ({ ...list, paused: true }));
  deadReads.assistantEntry({ type: "assistant.entry", opening: "B", entry: { id: "e", kind: "agent", text: "", status: "" } } as never);
  assert.deepEqual(queries.getQueryData(keys.jobs(next)), own);
  assert.deepEqual(queries.getQueryData(keys.assistant(next)), status);
});

test("a setting written to the next core does not wait for one the dead core never answers", async () => {
  let end!: () => void;
  const open = writeSettingInOrder(settingKeyOf(coreKey(createCoreClient(endpoint)), "ui.theme"), () => new Promise<void>((resolve) => (end = resolve)));
  const next = settingKeyOf(coreKey(createCoreClient(endpoint)), "ui.theme");
  assert.equal(settingWriteWaits(next), false);
  assert.equal(await writeSettingInOrder(next, () => Promise.resolve("written")), "written");
  end();
  await open;
});

test("every query key is under its core launch, so none is shared between two", () => {
  const core = coreKey(createCoreClient(endpoint));
  for (const [name, key] of Object.entries(keys) as [string, (core: CoreKey, ...ids: string[]) => readonly string[]][]) {
    assert.deepEqual(key(core, "a", "b").slice(0, 2), ["core", core], name);
  }
});
