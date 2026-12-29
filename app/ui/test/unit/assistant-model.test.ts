import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  type AssistantEntry,
  type AssistantStatus,
  MAX_ENTRIES,
  agentForgets,
  applyChanged,
  canStartThread,
  threadToContinue,
  threadToRead,
  fileName,
  formatCommand,
  isRunning,
  type PendingStop,
  stillStopping,
  needsAssistantRefresh,
  newerStatus,
  readInScope,
  readNewer,
  parseCommand,
  DOCK_DEFAULT_WIDTH,
  DOCK_MAX_WIDTH,
  DOCK_MIN_WIDTH,
  TITLE_MAX,
  clampDockWidth,
  isDockShortcut,
  formatTokens,
  isMode,
  MODES,
  threadDate,
  usageLabel,
  pendingApprovals,
  planReady,
  stateLabel,
  threadTitle,
  uiAction,
  upsertEntry,
} from "../../src/assistant/model.ts";

const entry = (id: string, fields: Partial<AssistantEntry> = {}): AssistantEntry => ({
  id,
  kind: "agent",
  text: "",
  title: "",
  status: "",
  detail: "",
  source: "",
  external: false,
  attachments: [],
  attachmentPaths: [],
  mentions: [],
  writes: "",
  workflowApproval: null,
  threadInstance: 0,
  ...fields,
});

const status = (fields: Partial<AssistantStatus> = {}): AssistantStatus => ({
  state: "ready",
  message: "",
  command: ["agent"],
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

test("upsertEntry replaces an entry with the same id and appends new ones", () => {
  let s = status({ entries: [entry("e1", { text: "Hel" })] });
  s = upsertEntry(s, entry("e1", { text: "Hello" }));
  s = upsertEntry(s, entry("e2", { kind: "user", text: "hi" }));
  assert.deepEqual(
    s.entries.map((e) => [e.id, e.text]),
    [
      ["e1", "Hello"],
      ["e2", "hi"],
    ],
  );
});

test("upsertEntry keeps the newest MAX_ENTRIES", () => {
  let s = status();
  for (let i = 0; i < MAX_ENTRIES + 5; i++) s = upsertEntry(s, entry(`e${i}`));
  assert.equal(s.entries.length, MAX_ENTRIES);
  assert.equal(s.entries[0]?.id, "e5");
});

test("applyChanged keeps the transcript, except when a new session starts or the thread clears", () => {
  const before = status({ threadId: "t1", entries: [entry("e1")] });
  const { entries: _entries, ...changed } = status({ state: "busy", threadId: "t1" });
  assert.equal(_entries.length, 0);
  assert.equal(applyChanged(before, changed).entries.length, 1);
  assert.equal(applyChanged(before, changed).state, "busy");
  assert.equal(applyChanged(before, { ...changed, state: "stopped", threadId: "t1" }).entries.length, 1);
  assert.equal(applyChanged(before, { ...changed, state: "stopped", threadId: null }).entries.length, 0);
  assert.equal(applyChanged(before, { ...changed, state: "starting" }).entries.length, 0);
  assert.deepEqual(applyChanged(undefined, changed).entries, []);
});

test("an older status never replaces a newer one", () => {
  const ready = status({ state: "ready", mode: "manual", revision: 7 });
  const lateStart = status({ state: "starting", mode: "accept_edits", revision: 5 });
  assert.equal(newerStatus(ready, lateStart), ready, "a late start answer keeps the newer status");
  assert.equal(newerStatus(undefined, lateStart), lateStart);
  const next = status({ state: "busy", revision: 8 });
  assert.equal(newerStatus(ready, next), next);
  const { entries, ...older } = lateStart;
  assert.equal(entries.length, 0);
  assert.equal(applyChanged(ready, older), ready, "an older assistant.changed is ignored");
  assert.equal(applyChanged(ready, { ...older, revision: 7, state: "busy" }).state, "busy");
  // A restarted core counts again from zero: its status is not older.
  const restarted = status({ state: "stopped", revision: 1, coreInstance: "core-2" });
  assert.equal(newerStatus(ready, restarted), restarted);
});

test("a status read looks at the cache only after it is answered", async () => {
  let cache: AssistantStatus | undefined = status({ state: "ready", mode: "auto", revision: 3 });
  let answer: (value: AssistantStatus) => void = () => undefined;
  const held = new Promise<AssistantStatus>((resolve) => { answer = resolve; });
  const reading = readNewer(() => held, () => cache);
  // Manual arrives by event while the read is on its way; then the read answers with the older Auto.
  cache = status({ state: "ready", mode: "manual", revision: 4 });
  answer(status({ state: "ready", mode: "auto", revision: 3 }));
  assert.equal((await reading).mode, "manual");
  const newer = status({ state: "busy", mode: "manual", revision: 5 });
  assert.equal(await readNewer(async () => newer, () => cache), newer);
});

test("isRunning, pendingApprovals and stateLabel", () => {
  assert.equal(isRunning(undefined), false);
  assert.equal(isRunning(status({ state: "stopped" })), false);
  assert.equal(isRunning(status({ state: "error" })), false);
  assert.equal(isRunning(status({ state: "busy" })), true);
  const pending = entry("e2", { kind: "approval", status: "pending" });
  const entries = [entry("e1", { kind: "approval", status: "allowed" }), pending, entry("e3", { status: "pending" })];
  assert.deepEqual(pendingApprovals(entries), [pending]);
  assert.equal(stateLabel(status({ state: "busy", entries })), "needs you");
  assert.equal(stateLabel(status({ state: "busy" })), "working");
  assert.equal(stateLabel(status({ state: "error" })), "error");
  assert.equal(stateLabel(status({ state: "ready" })), null);
});

test("parseCommand splits on whitespace and groups quotes; formatCommand round-trips", () => {
  assert.deepEqual(parseCommand("  agy   acp "), ["agy", "acp"]);
  assert.deepEqual(parseCommand('"C:\\Program Files\\agent\\agent.exe" --model \'big one\' ""'), [
    "C:\\Program Files\\agent\\agent.exe",
    "--model",
    "big one",
    "",
  ]);
  assert.deepEqual(parseCommand(""), []);
  for (const parts of [["agy", "acp"], ["C:\\Program Files\\a.exe", "x y", ""]]) {
    assert.deepEqual(parseCommand(formatCommand(parts)), parts);
  }
});

test("uiAction accepts only well-formed commands", () => {
  assert.deepEqual(uiAction({ command: "show_workspace", args: { workspace: "arrange" } }), { kind: "workspace", workspace: "arrange" });
  assert.equal(uiAction({ command: "show_workspace", args: { workspace: "settings" } }), null);
  assert.deepEqual(uiAction({ command: "select_gap", args: { after: "c001", before: "c002" } }), { kind: "gap", gap: ["c001", "c002"] });
  assert.equal(uiAction({ command: "select_gap", args: { after: "c001" } }), null);
  assert.equal(uiAction({ command: "select_gap", args: { after: 1, before: 2 } }), null);
  assert.deepEqual(uiAction({ command: "set_compare_mode", args: { mode: "onion" } }), { kind: "compare", mode: "onion" });
  assert.equal(uiAction({ command: "set_compare_mode", args: { mode: "wipe" } }), null);
});

describe("dock", () => {
  test("the width stays inside its bounds and leaves the workspace room", () => {
    assert.equal(clampDockWidth(500, 1600), 500);
    assert.equal(clampDockWidth(120, 1600), DOCK_MIN_WIDTH);
    assert.equal(clampDockWidth(5000, 4000), DOCK_MAX_WIDTH);
    assert.equal(clampDockWidth(800, 1000), 640); // 1000 - 360 for the workspace
    assert.equal(clampDockWidth(800, 500), DOCK_MIN_WIDTH); // a tiny window still gets the minimum
    assert.equal(clampDockWidth(Number.NaN, 1600), DOCK_DEFAULT_WIDTH);
    assert.equal(clampDockWidth(420.6, 1600), 421);
  });

  test("the thread is titled by its first message, on one line and shortened", () => {
    assert.equal(threadTitle([]), "New thread");
    assert.equal(threadTitle([entry("e1", { kind: "notice", text: "hi" }), entry("e2", { kind: "user", text: "  " })]), "New thread");
    assert.equal(threadTitle([entry("e1", { kind: "user", text: "Fill\n the   gaps" }), entry("e2", { kind: "user", text: "later" })]), "Fill the gaps");
    const long = threadTitle([entry("e1", { kind: "user", text: "x".repeat(200) })]);
    assert.equal(long.length, TITLE_MAX);
    assert.ok(long.endsWith("…"));
  });

  test("Mod+Shift+A toggles the dock", () => {
    const key = (k: string, mods: Partial<Record<"ctrlKey" | "metaKey" | "altKey" | "shiftKey", boolean>>) =>
      ({ key: k, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...mods });
    assert.equal(isDockShortcut(key("A", { ctrlKey: true, shiftKey: true })), true);
    assert.equal(isDockShortcut(key("a", { metaKey: true, shiftKey: true })), true);
    assert.equal(isDockShortcut(key("a", { ctrlKey: true })), false);
    assert.equal(isDockShortcut(key("A", { ctrlKey: true, shiftKey: true, altKey: true })), false);
    assert.equal(isDockShortcut(key("B", { ctrlKey: true, shiftKey: true })), false);
  });
});

describe("attachments", () => {
  test("names a file by the last part of either kind of path", () => {
    assert.equal(fileName(String.raw`C:\x\sketch.png`), "sketch.png");
    assert.equal(fileName("/x/y/ref.jpg"), "ref.jpg");
  });
});

test("permission modes: four, no bypass, and when a plan can run", () => {
  assert.deepEqual(MODES.map((m) => m.id), ["manual", "accept_edits", "plan", "auto"]);
  assert.equal(isMode("auto"), true);
  assert.equal(isMode("bypass"), false);
  assert.equal(isMode(undefined), false);
  const answered = [entry("u", { kind: "user" }), entry("p", { kind: "plan" }), entry("a", { kind: "agent" })];
  assert.equal(planReady("plan", "ready", answered), true);
  assert.equal(planReady("manual", "ready", answered), false);
  assert.equal(planReady("plan", "busy", answered), false);
  assert.equal(planReady("plan", "ready", answered.slice(0, 2)), false); // no reply yet
  assert.equal(planReady("plan", "ready", []), false);
});

test("context use and past thread dates", () => {
  assert.deepEqual([950, 12_400, 200_000, 1_000_000, 1_250_000].map(formatTokens), ["950", "12k", "200k", "1M", "1.3M"]);
  assert.equal(usageLabel({ used: 1000, size: 200_000 }), "1k / 200k");
  assert.equal(usageLabel(null), null);
  assert.equal(usageLabel({ used: 0, size: 0 }), null);
  const now = new Date(2026, 11, 11, 15, 0);
  assert.doesNotMatch(threadDate(new Date(2026, 11, 11, 9, 30).getTime() / 1000, now), /2026/); // today: the time
  assert.match(threadDate(new Date(2026, 10, 2).getTime() / 1000, now), /2026/);
});

test("the dock's Stopping ends with the stopped status and never shows on the next thread", () => {
  const at = (state: AssistantStatus["state"], threadInstance: number, revision: number) => status({ state, threadInstance, revision });
  const pending: PendingStop = { opening: "o1", instance: 3 };
  // Sent: the thread still runs.
  assert.equal(stillStopping(pending, at("busy", 3, 5), "o1"), true);
  // The 202 changes nothing; the stopped status (its instance moved on) ends it, also before the answer.
  assert.equal(stillStopping(pending, at("stopped", 4, 6), "o1"), false);
  // A new thread in the same mounted dock: running again, but another instance, so no old banner.
  assert.equal(stillStopping(pending, at("ready", 5, 7), "o1"), false);
  // Another opening never shows it either.
  assert.equal(stillStopping(pending, at("busy", 3, 5), "o2"), false);
  assert.equal(stillStopping(null, at("busy", 3, 5), "o1"), false);
});

test("starts require completion, including a refresh after a missed event", async () => {
  assert.equal(canStartThread(undefined, false), false);
  for (const state of ["starting", "ready", "busy"] as const) {
    assert.equal(canStartThread(status({ state }), false), false);
  }
  const running = status({ state: "ready", threadInstance: 3, revision: 5 });
  const stopped = status({ state: "stopped", threadInstance: 4, revision: 6 });
  const event = { type: "assistant.changed", opening: "A", assistant: stopped } as const;
  assert.equal(needsAssistantRefresh(running, "A", event), false);
  assert.equal(needsAssistantRefresh(running, "B", event), true);
  assert.equal(needsAssistantRefresh({ ...running, threadInstance: 5 }, "A", event), true);
  const refreshed = await readNewer(async () => stopped, () => running);
  assert.equal(stillStopping({ opening: "A", instance: 3 }, refreshed, "A"), false);
  assert.equal(canStartThread(refreshed, false), true);
  assert.equal(canStartThread(refreshed, true), false);
  assert.equal(canStartThread(status({ state: "error" }), false), true);
  const successor = status({ state: "ready", threadInstance: 5, revision: 7 });
  assert.equal(canStartThread(await readNewer(async () => stopped, () => successor), false), false);
});

test("History offers the current thread to read and continue only once its agent ended", () => {
  for (const state of ["starting", "ready", "busy"] as const) {
    assert.equal(threadToRead("t1", status({ state, threadId: "t1" })), null);
    assert.equal(threadToRead("t2", status({ state, threadId: "t1" })), "t2");
  }
  for (const state of ["stopped", "error"] as const) {
    assert.equal(threadToRead("t1", status({ state, threadId: "t1" })), "t1");
  }
  assert.equal(threadToRead("t1", undefined), "t1");
  assert.equal(threadToRead(null, status({ state: "ready", threadId: null })), null);
});

test("the next message goes on with the conversation on screen, unless nothing was said in it", () => {
  const said = (kind: AssistantEntry["kind"]): AssistantEntry => entry("e1", { kind });
  for (const state of ["stopped", "error"] as const) {
    assert.equal(threadToContinue(status({ state, threadId: "t1", entries: [said("user"), said("notice")] })), "t1");
    // A long answer can push the user's messages out of the transcript.
    assert.equal(threadToContinue(status({ state, threadId: "t1", entries: [said("agent")] })), "t1");
    // An agent that failed before the first message left only its notice.
    assert.equal(threadToContinue(status({ state, threadId: "t1", entries: [said("notice")] })), undefined);
    assert.equal(threadToContinue(status({ state, threadId: "t1", entries: [] })), undefined);
  }
  // After a project switch or a new core nothing is on screen.
  assert.equal(threadToContinue(status({ state: "stopped", threadId: null, entries: [] })), undefined);
  assert.equal(threadToContinue(undefined), undefined);
});

test("another agent, or an edited command, does not remember the conversation the next message continues", () => {
  const talked = (fields: Partial<AssistantStatus>) => status({ state: "stopped", threadId: "t1", command: ["agent", "acp"], entries: [entry("e1", { kind: "user" })], ...fields });
  assert.equal(agentForgets(talked({}), ["agent", "acp"]), false);
  assert.equal(agentForgets(talked({}), ["other"]), true);
  assert.equal(agentForgets(talked({ state: "error" }), ["agent", "acp", "--fast"]), true);
  assert.equal(agentForgets(talked({}), ["agent acp"]), true);
  // Nothing to say while an agent runs, or when the message begins a conversation.
  for (const state of ["starting", "ready", "busy"] as const) assert.equal(agentForgets(talked({ state }), ["other"]), false);
  assert.equal(agentForgets(talked({ entries: [] }), ["other"]), false);
  assert.equal(agentForgets(undefined, ["other"]), false);
});

test("a read is made again when the open project changed under it, and keeps the scope of its last read", async () => {
  // At launch: the first read goes out before the UI knows the project, and the project arrives first.
  let opening = "unknown";
  let rereads = 0;
  const answers = ["for-unknown", "for-a", "unused"];
  const read = await readInScope(
    () => opening,
    () => {
      const answer = Promise.resolve(answers.shift()!);
      opening = "a";
      return answer;
    },
    () => (rereads += 1),
  );
  assert.deepEqual(read, { value: "for-a", scope: "a" });
  assert.equal(rereads, 1);

  // Nothing changed: one read, no more.
  assert.deepEqual(await readInScope(() => opening, () => Promise.resolve(answers.shift()!), () => (rereads += 1)), { value: "unused", scope: "a" });
  assert.equal(rereads, 1);

  // A failed read is the caller's to handle, never repeated here.
  await assert.rejects(readInScope(() => opening, () => Promise.reject(new Error("offline"))), /offline/);
});
