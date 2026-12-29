import { CoreError } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import {
  ASSISTANT_DRAFT_LABEL,
  ASSISTANT_SENDING_LABEL,
  ASSISTANT_WAITING_LABEL,
  type AssistantMessage,
  type WaitingMessage,
  activeSendClientId,
  composerDraftContent,
  composerSnapshot,
  countsAsKept,
  failureText,
  flushWaiting,
  hasAssistantDraft,
  hasOpenSend,
  hasUnreceivedWaiting,
  hasUnsentComposerDraft,
  isMessageReceived,
  keptDraftLabel,
  matchesComposer,
  newClientMessageId,
  receivedSendQuitDraft,
  returnToComposer,
  shouldFlushWaiting,
  trackReceivedSend,
  useAssistantDraftStore,
  waitingDraftContent,
} from "../../src/assistant/draft.ts";
import type { Chip } from "../../src/assistant/editor.ts";
import { wouldLose } from "../../src/frame/leaving.ts";
import { registerDraft } from "../../src/state/projectDrafts.ts";

const cutChip: Chip = { kind: "cut", id: "c1", label: "img001.png" };
const imageChip: Chip = { kind: "image", path: "/a/ref.png", label: "ref.png" };
const sampleMessage: AssistantMessage = { text: "hello", images: [], mentions: [] };
const sampleSent = composerSnapshot("hello", []);

describe("assistant draft helpers", () => {
  afterEach(() => {
    useAssistantDraftStore.getState().reset();
  });

  test("hasAssistantDraft and hasUnsentComposerDraft ignore empty or whitespace-only text without attachments or waiting message", () => {
    assert.equal(hasAssistantDraft({ text: "", chips: [], waiting: null }), false);
    assert.equal(hasAssistantDraft({ text: "   \n\t  ", chips: [], waiting: null }), false);
    assert.equal(hasAssistantDraft({ text: "hello", chips: [], waiting: null }), true);
    assert.equal(hasAssistantDraft({ text: "", chips: [cutChip], waiting: null }), true);
    assert.equal(hasAssistantDraft({ text: "   ", chips: [imageChip], waiting: null }), true);

    const waiting: WaitingMessage = { clientId: "w-1", opening: "op-1", message: sampleMessage, instance: null, sent: sampleSent };
    assert.equal(hasAssistantDraft({ text: "", chips: [], waiting }), true);
    // When the box still matches what is waiting, only the waiting draft counts (not duplicated).
    assert.equal(hasUnsentComposerDraft({ text: "hello", chips: [], waiting }), false);
    // When the user edits text or attaches a cut while waiting, both drafts count.
    assert.equal(hasUnsentComposerDraft({ text: "hello more", chips: [], waiting }), true);
    assert.equal(hasUnsentComposerDraft({ text: "hello", chips: [cutChip], waiting }), true);
    assert.equal(hasUnsentComposerDraft({ text: "   ", chips: [], waiting }), false);
  });

  test("matchesComposer compares text and chip keys accurately", () => {
    const snap = composerSnapshot("hi", [cutChip]);
    assert.equal(matchesComposer({ text: "hi", chips: [cutChip] }, snap), true);
    assert.equal(matchesComposer({ text: "hi!", chips: [cutChip] }, snap), false);
    assert.equal(matchesComposer({ text: "hi", chips: [] }, snap), false);
    assert.equal(matchesComposer({ text: "hi", chips: [imageChip] }, snap), false);
  });

  test("labels and snapshot contents reflect changes in text, attachments and waiting message", () => {
    assert.equal(ASSISTANT_DRAFT_LABEL, "the assistant message (Send)");
    assert.equal(ASSISTANT_WAITING_LABEL, "an assistant message waiting for the agent");

    const a = composerDraftContent({ text: "hi", chips: [] });
    const b = composerDraftContent({ text: "hi!", chips: [] });
    const c = composerDraftContent({ text: "hi", chips: [cutChip] });
    const d = composerDraftContent({ text: "hi", chips: [cutChip, imageChip] });
    assert.deepEqual(a, composerDraftContent({ text: "hi", chips: [] }));
    assert.notDeepEqual(a, b);
    assert.notDeepEqual(a, c);
    assert.notDeepEqual(c, d);

    assert.deepEqual(waitingDraftContent(null), []);
    const w1: WaitingMessage = { clientId: "w-1", opening: "op-1", message: sampleMessage, instance: null, sent: sampleSent };
    const w2: WaitingMessage = { clientId: "w-2", opening: "op-1", message: sampleMessage, instance: 2, sent: composerSnapshot("other", [cutChip]) };
    assert.notDeepEqual(waitingDraftContent(w1), waitingDraftContent(w2));
  });

  test("shouldFlushWaiting handles waiting, ready, other thread, stale status, and ended agent", () => {
    assert.equal(shouldFlushWaiting(null, "op-1", "ready", 1), "wait");

    const pending: WaitingMessage = { clientId: "w-1", opening: "op-1", message: sampleMessage, instance: null, sent: sampleSent };
    // Before start answers, pre-start stopped/error state must not drop the waiting message.
    assert.equal(shouldFlushWaiting(pending, "op-1", "stopped", 0), "wait");
    assert.equal(shouldFlushWaiting(pending, "op-1", "error", 0), "wait");
    assert.equal(shouldFlushWaiting(pending, "op-2", "starting", 1), "drop-other-thread");

    const bound: WaitingMessage = { clientId: "w-2", opening: "op-1", message: sampleMessage, instance: 2, sent: sampleSent };
    assert.equal(shouldFlushWaiting(bound, "op-1", "starting", 2), "wait");
    assert.equal(shouldFlushWaiting(bound, "op-1", "ready", 2), "send");
    assert.equal(shouldFlushWaiting(bound, "op-1", "ready", 3), "drop-other-thread");
    // Stale pre-start status from an older thread instance must wait.
    assert.equal(shouldFlushWaiting(bound, "op-1", "stopped", 1), "wait");
    // Stopped or error on the started instance (or unknown instance) drops waiting and keeps the draft.
    assert.equal(shouldFlushWaiting(bound, "op-1", "stopped", 2), "drop-ended");
    assert.equal(shouldFlushWaiting(bound, "op-1", "error", 2), "drop-ended");
    assert.equal(shouldFlushWaiting(bound, "op-1", "error", undefined), "drop-ended");
  });

  test("useAssistantDraftStore preserves newer edits on send, guards late file picks by epoch, and handles waiting lifecycle", () => {
    const store = useAssistantDraftStore;
    store.getState().setText("draft text");
    store.getState().setChips([cutChip]);
    store.getState().setChips((cur) => [...cur, imageChip]);
    assert.equal(store.getState().text, "draft text");
    assert.deepEqual(store.getState().chips, [cutChip, imageChip]);

    const sentSnap = composerSnapshot("draft text", [cutChip, imageChip]);
    const entry: WaitingMessage = { clientId: "w-1", opening: "op-1", message: sampleMessage, instance: null, sent: sentSnap };
    const other: WaitingMessage = { clientId: "w-2", opening: "op-1", message: sampleMessage, instance: null, sent: sentSnap };
    store.getState().setWaiting(entry);
    // Binding/clearing a different reference does nothing.
    store.getState().bindWaitingInstance(other, 9);
    assert.equal(store.getState().waiting?.instance, null);
    store.getState().clearWaiting(other);
    assert.equal(store.getState().waiting, entry);

    // Binding the active waiting message records its instance.
    store.getState().bindWaitingInstance(entry, 4);
    const bound = store.getState().waiting!;
    assert.equal(bound.instance, 4);

    // Failed send clears waiting and keeps the unchanged text + chips as they are.
    store.getState().returnWaiting(bound, "refused");
    assert.equal(store.getState().waiting, null);
    assert.equal(store.getState().failure, "refused");
    assert.equal(store.getState().text, "draft text");
    assert.deepEqual(store.getState().chips, [cutChip, imageChip]);

    // Finishing or returning a message that no longer waits is a no-op.
    store.getState().finishWaiting(bound);
    store.getState().returnWaiting(bound, "again");
    assert.equal(store.getState().text, "draft text");
    assert.equal(store.getState().failure, "refused");

    // A1: Successful waiting send keeps text + chips if the user edited the box while waiting.
    store.getState().setWaiting(entry);
    assert.equal(store.getState().failure, null, "a new try clears the last failure");
    store.getState().setText("newer follow-up text");
    store.getState().finishWaiting(entry);
    assert.equal(store.getState().waiting, null);
    assert.equal(store.getState().text, "newer follow-up text");
    assert.equal(store.getState().chips.length, 2);

    // Successful waiting send clears text + chips when the box still matches what was sent.
    const unchangedEntry: WaitingMessage = {
      clientId: "w-3",
      opening: "op-1",
      message: sampleMessage,
      instance: 4,
      sent: composerSnapshot("newer follow-up text", [cutChip, imageChip]),
    };
    store.getState().setWaiting(unchangedEntry);
    store.getState().finishWaiting(unchangedEntry);
    assert.equal(store.getState().waiting, null);
    assert.equal(store.getState().text, "");
    assert.deepEqual(store.getState().chips, []);

    // A1: Normal send clears only what was sent.
    const epochA = store.getState().epoch;
    store.getState().setText("first message");
    const first = { clientId: "s-1", sent: composerSnapshot("first message", []) };
    store.getState().startSending(first);
    store.getState().setText("edited while sending");
    assert.equal(store.getState().finishSending(first, null), false);
    assert.equal(store.getState().text, "edited while sending");
    const second = { clientId: "s-2", sent: composerSnapshot("edited while sending", []) };
    store.getState().startSending(second);
    assert.equal(store.getState().finishSending(first, "late"), false, "only the message on its way counts");
    assert.equal(store.getState().sending, second);
    assert.equal(store.getState().finishSending(second, null), true);
    assert.equal(store.getState().text, "");

    // C2: addChipsIfEpoch adds on matching epoch, ignores empty arrays and stale epochs after reset().
    store.getState().addChipsIfEpoch(epochA, []);
    assert.deepEqual(store.getState().chips, []);
    store.getState().addChipsIfEpoch(epochA, [cutChip]);
    assert.deepEqual(store.getState().chips, [cutChip]);

    store.getState().setWaiting(entry);
    store.getState().reset();
    assert.equal(store.getState().text, "");
    assert.deepEqual(store.getState().chips, []);
    assert.equal(store.getState().waiting, null);
    assert.ok(store.getState().epoch > epochA);

    store.getState().addChipsIfEpoch(epochA, [imageChip]);
    assert.deepEqual(store.getState().chips, [], "late file pick from previous project must be ignored");

  });

  test("an unsent message comes back in front of what the box holds, and nothing twice", () => {
    const sent = composerSnapshot("hello", [cutChip]);
    const back = (text: string, chips: Chip[] = [cutChip]) => returnToComposer({ text, chips }, sent);
    assert.deepEqual(back("hello"), { text: "hello", chips: [cutChip] }, "an unchanged box stays as it is");
    assert.deepEqual(back("second"), { text: "hello\nsecond", chips: [cutChip] });
    assert.deepEqual(back("second", [imageChip]), { text: "hello\nsecond", chips: [cutChip, imageChip] });
    assert.deepEqual(back("second", [imageChip, cutChip]), { text: "hello\nsecond", chips: [cutChip, imageChip] });
    assert.deepEqual(back("", []), { text: "hello", chips: [cutChip] }, "no line break before an empty box");
    assert.deepEqual(back("  \n", []), { text: "hello", chips: [cutChip] });
    // The box still starts with the message: it is not added again.
    for (const text of ["hello ", "hello there", "hello\nsecond", " hello there"]) assert.equal(back(text).text, text);
    // Everything else puts it back: twice is better than lost.
    for (const [message, box] of [
      ["Fill gap 1", "Fill gap 12 with rain"],
      ["a", "apple"],
      ["yes", "Did you mean yes or no?"],
      ["hello", "please hello"],
      ["hello", "hello, there"],
      ["no", "now remove the new cut"],
    ] as const) {
      assert.equal(returnToComposer({ text: box, chips: [] }, composerSnapshot(message, [])).text, `${message}\n${box}`);
    }
    // Above the limit of one message every attachment stays; the core refuses it and says why.
    const images = (name: string): Chip[] => [1, 2, 3].map((i) => ({ kind: "image", path: `/${name}${i}.png`, label: name }));
    assert.equal(returnToComposer({ text: "b", chips: images("b") }, composerSnapshot("a", images("a"))).chips.length, 6);
  });

  test("a failed start, send or stop brings the message back once, never after a project switch", () => {
    const store = useAssistantDraftStore;
    const waiting = (): WaitingMessage => ({ clientId: "w-1", opening: "op-1", message: sampleMessage, instance: 2, sent: composerSnapshot("hello", [cutChip]) });
    const stopped = waiting();
    store.getState().setText("hello");
    store.getState().setChips([cutChip]);
    store.getState().setWaiting(stopped);
    store.getState().setText("second");
    store.getState().returnWaiting(stopped, null);
    store.getState().returnWaiting(stopped, null);
    assert.equal(store.getState().text, "hello\nsecond");
    assert.deepEqual(store.getState().chips, [cutChip]);
    assert.equal(store.getState().failure, null, "the status says why an agent ended");

    const sending = { clientId: "s-1", sent: composerSnapshot("hello\nsecond", [cutChip]) };
    store.getState().startSending(sending);
    store.getState().setText("third");
    store.getState().setChips([]);
    assert.equal(store.getState().finishSending(sending, "refused"), false);
    assert.equal(store.getState().text, "hello\nsecond\nthird");
    assert.deepEqual(store.getState().chips, [cutChip]);
    assert.equal(store.getState().failure, "refused");
    assert.equal(store.getState().sending, null);
    store.getState().setFailure(null);
    assert.equal(store.getState().failure, null);

    const lateWaiting = waiting();
    store.getState().setWaiting(lateWaiting);
    store.getState().startSending(sending);
    store.getState().setFailure("old project");
    store.getState().reset();
    assert.equal(store.getState().failure, null);
    assert.equal(store.getState().sending, null);
    store.getState().setText("project B");
    store.getState().returnWaiting(lateWaiting, "late");
    store.getState().finishSending(sending, "late");
    assert.equal(store.getState().text, "project B");
    assert.deepEqual(store.getState().chips, []);
    assert.equal(store.getState().failure, null);
  });

  test("only its answer ends a first message on its way, not a status that comes first", async () => {
    const store = useAssistantDraftStore;
    const settled = () => new Promise((resolve) => setImmediate(resolve));
    const flushing: { current: WaitingMessage | null } = { current: null };
    let answer!: { resolve: () => void; reject: (error: Error) => void };
    let requests = 0;
    const send = () => {
      requests += 1;
      return new Promise<void>((resolve, reject) => (answer = { resolve, reject }));
    };
    const flush = (state: string, threadInstance: number, opening = "op-1") => flushWaiting(flushing, opening, { state, threadInstance }, send);
    const wait = () => {
      store.getState().setText("hello");
      store.getState().setWaiting({ clientId: "w-1", opening: "op-1", message: sampleMessage, instance: 2, sent: sampleSent });
      store.getState().setText("newer");
    };

    // The core took the message and the agent ended at once: the error comes before the answer.
    wait();
    flush("starting", 2);
    assert.equal(requests, 0);
    flush("ready", 2);
    flush("error", 3);
    assert.equal(store.getState().text, "newer", "a message that may have gone out must not come back");
    flush("ready", 2);
    assert.equal(requests, 1, "sent once");
    answer.resolve();
    await settled();
    assert.equal(store.getState().text, "newer");
    assert.equal(store.getState().waiting, null);
    assert.equal(flushing.current, null);

    // Refused: it comes back with the reason.
    wait();
    flush("ready", 2);
    answer.reject(new Error("refused"));
    await settled();
    assert.equal(store.getState().text, "hello\nnewer");
    assert.equal(store.getState().failure, "refused");

    // The agent ended before it was ready, or another thread is ready: back without a request.
    for (const [state, instance] of [["stopped", 3], ["ready", 5]] as const) {
      wait();
      flush(state, instance);
      assert.equal(store.getState().text, "hello\nnewer");
      assert.equal(store.getState().waiting, null);
    }
    // Another opening: dropped.
    wait();
    flush("ready", 2, "op-2");
    assert.equal(store.getState().text, "newer");
    assert.equal(store.getState().waiting, null);
    assert.equal(requests, 2);
  });

  test("a ready -> busy -> ready cycle while the first message's answer is held never flushes twice, and a switch never blocks the next project", async () => {
    const store = useAssistantDraftStore;
    const settled = () => new Promise((resolve) => setImmediate(resolve));
    const flushing: { current: WaitingMessage | null } = { current: null };
    let answer!: { resolve: () => void; reject: (error: Error) => void };
    let requests = 0;
    const send = () => {
      requests += 1;
      return new Promise<void>((resolve, reject) => (answer = { resolve, reject }));
    };
    const flush = (state: string, threadInstance: number) => flushWaiting(flushing, "op-1", { state, threadInstance }, send);

    store.getState().setText("hello");
    store.getState().setChips([cutChip]);
    store.getState().setWaiting({
      clientId: "w-548",
      opening: "op-1",
      message: sampleMessage,
      instance: 2,
      sent: composerSnapshot("hello", [cutChip]),
    });
    flush("ready", 2);
    assert.equal(requests, 1);
    // Core events finish the turn before the HTTP response arrives.
    flush("busy", 2);
    flush("ready", 2);
    assert.equal(requests, 1, "returning to ready must not flush the waiting message a second time");
    assert.notEqual(store.getState().waiting, null, "waiting stays set until the answer arrives");
    answer.resolve();
    await settled();
    assert.equal(store.getState().waiting, null);
    assert.equal(store.getState().text, "");
    assert.deepEqual(store.getState().chips, []);

    // A normal send left open by a project switch never blocks the next project.
    const oldSend = { clientId: "s-old", sent: composerSnapshot("project A", [cutChip]) };
    store.getState().setText("project A");
    store.getState().setChips([cutChip]);
    store.getState().startSending(oldSend);
    assert.equal(store.getState().sending, oldSend);
    store.getState().reset();
    assert.equal(store.getState().sending, null, "reset clears an open send for the next project");

    const nextSend = { clientId: "s-next", sent: composerSnapshot("project B", []) };
    store.getState().setText("project B");
    store.getState().startSending(nextSend);
    // Late answer from project A does not disturb project B's send or text.
    assert.equal(store.getState().finishSending(oldSend, null), false);
    assert.equal(store.getState().finishSending(oldSend, "late error"), false);
    assert.equal(store.getState().sending, nextSend);
    assert.equal(store.getState().text, "project B");
    assert.equal(store.getState().failure, null);
    assert.equal(store.getState().finishSending(nextSend, null), true);
    assert.equal(store.getState().sending, null);
    assert.equal(store.getState().text, "");
  });

  test("a message on its way counts as unsent once the box no longer holds it, until its answer", () => {
    const store = useAssistantDraftStore;
    assert.equal(ASSISTANT_SENDING_LABEL, "an assistant message still being sent");
    store.getState().setText("hello");
    assert.equal(hasOpenSend(store.getState()), false);
    const first = { clientId: "s-open", sent: composerSnapshot("hello", []) };
    store.getState().startSending(first);
    assert.equal(hasOpenSend(store.getState()), false, "the box still holds it and counts itself");
    store.getState().setText("");
    assert.equal(hasOpenSend(store.getState()), true);
    store.getState().finishSending(first, null);
    assert.equal(hasOpenSend(store.getState()), false, "it arrived");
    store.getState().startSending(first);
    store.getState().finishSending(first, "refused");
    assert.equal(hasOpenSend(store.getState()), false);
    assert.equal(store.getState().text, "hello");
  });

  test("a draft set aside when the core goes away comes back only into its own project", () => {
    const store = useAssistantDraftStore;
    const s = () => store.getState();
    s().showProject("/a");
    s().setText("draft");
    s().setChips([cutChip]);
    s().setFailure("why");
    const epoch = s().epoch;
    s().setAside();
    assert.equal(s().text, "");
    assert.deepEqual(s().chips, []);
    assert.ok(s().epoch > epoch, "a late file pick is not added");
    s().setAside();
    assert.deepEqual(s().asides.map((a) => a.text), ["draft"], "a workbench that never showed a project keeps what was set aside");

    // Another project, or none: nothing moves into it, also when that core goes away again.
    for (const other of ["/b", null]) {
      s().showProject(other);
      assert.equal(s().text, "");
      assert.equal(s().failure, null);
    }
    s().setAside();
    s().showProject("/b");
    assert.equal(s().text, "");
    s().reset();
    s().showProject("/a");
    assert.equal(s().text, "draft");
    assert.deepEqual(s().chips, [cutChip]);
    assert.equal(s().failure, "why");
    assert.deepEqual(s().asides, []);

    // A notice alone does not replace a message set aside for another project.
    s().setAside();
    s().showProject("/b");
    s().setFailure("only a notice");
    s().setAside();
    assert.deepEqual(s().asides.map((a) => a.folder), ["/a", "/b"]);
    s().showProject("/a");
    assert.equal(s().text, "draft");
    s().reset();
    s().setFailure("only a notice");
    s().setAside();
    s().showProject("/a");
    assert.equal(s().failure, "only a notice");

    // Leaving the project as the user decided does not set anything aside.
    s().reset();
    s().showProject("/b");
    s().showProject("/a");
    assert.equal(s().text, "");

    // Save as changes the folder within an opening; the draft belongs to the new one.
    s().setText("saved as");
    s().showProject("/copy");
    s().setAside();
    s().showProject("/a");
    assert.equal(s().text, "");
    s().showProject("/copy");
    assert.equal(s().text, "saved as");
  });

  test("a draft is kept for every project whose core went away, and comes back once", () => {
    const store = useAssistantDraftStore;
    const s = () => store.getState();
    s().reset();
    s().showProject("/first", "First");
    s().setText("for the first");
    s().setAside();
    assert.equal(s().folder, undefined, "the box stays closed until the next core has said which project is open");
    s().showProject("/second", "Second");
    assert.equal(s().text, "");
    s().setText("for the second");
    s().setAside();
    s().showProject(null);
    assert.equal(s().folder, null, "no project open is an answer too");
    s().setText("for no project");
    s().setAside();
    const kept = () => s().asides.filter((a) => a.folder !== "/b");
    assert.deepEqual(kept().map((a) => a.text), ["for the first", "for the second", "for no project"]);
    assert.deepEqual(kept().map(keptDraftLabel), [
      'the assistant message kept for the project "First"',
      'the assistant message kept for the project "Second"',
      "the assistant message kept from when no project was open",
    ]);
    assert.ok(kept().every(countsAsKept));

    // The text comes back with the very change that opens the box.
    const seen: (readonly [string | null | undefined, string])[] = [];
    const stop = store.subscribe((state) => seen.push([state.folder, state.text]));
    s().showProject("/first", "First");
    stop();
    assert.deepEqual(seen, [["/first", "for the first"]]);
    assert.deepEqual(kept().map((a) => a.folder), ["/second", null]);

    // A switch the user decided keeps the others.
    s().reset();
    s().showProject("/second", "Second");
    assert.equal(s().text, "for the second");
    s().reset();
    s().showProject(null);
    assert.equal(s().text, "for no project");
    assert.deepEqual(kept(), []);

    // A notice alone is kept, but no text would be lost with it.
    s().reset();
    s().showProject("/first", "First");
    s().setFailure("only a notice");
    s().setAside();
    assert.deepEqual(kept().map(countsAsKept), [false]);
    s().showProject("/first", "First");
    s().reset();
    // A message on its way counts until its answer says that it arrived.
    const target = { clientId: "s-kept", sent: composerSnapshot("hello", []) };
    s().startSending(target);
    s().setAside();
    assert.deepEqual(kept().map(countsAsKept), [true]);
    s().finishSending(target, null);
    assert.deepEqual(kept().map(countsAsKept), [false]);
  });

  test("a message open when the core goes away comes back with what is known about it, and is not sent again", async () => {
    const store = useAssistantDraftStore;
    const s = () => store.getState();
    const restart = () => { s().setAside(); s().showProject("/a"); };
    const open = (instance: number | null): WaitingMessage => ({ clientId: "w-open", opening: "op-1", message: sampleMessage, instance, sent: sampleSent });
    s().showProject("/a");

    // A normal send.
    const sending = { clientId: "s-open", sent: composerSnapshot("hello", [cutChip]) };
    s().startSending(sending);
    s().setText("newer");
    restart();
    assert.equal(s().text, "hello\nnewer");
    assert.deepEqual(s().chips, [cutChip]);
    assert.match(s().failure ?? "", /may have reached the agent/);
    assert.equal(s().sending, null);
    s().finishSending(sending, "late");
    assert.equal(s().text, "hello\nnewer", "a late answer changes nothing");

    // A first message whose agent was still starting was not sent.
    s().reset();
    s().setWaiting(open(null));
    restart();
    assert.equal(s().text, "hello");
    assert.equal(s().waiting, null);
    assert.match(s().failure ?? "", /was not sent/);

    // One whose request went out may have arrived.
    s().reset();
    let requests = 0;
    const flushing: { current: WaitingMessage | null } = { current: null };
    const flush = () => flushWaiting(flushing, "op-1", { state: "ready", threadInstance: 2 }, () => {
      requests += 1;
      return new Promise(() => undefined);
    });
    s().setWaiting(open(2));
    flush();
    restart();
    flush();
    assert.equal(requests, 1);
    assert.equal(s().text, "hello");
    assert.match(s().failure ?? "", /may have reached the agent/);

    // The answer can still come between the two cores: then it is known.
    s().reset();
    s().setText("hello");
    const answered = { clientId: "s-ans", sent: composerSnapshot("hello", []) };
    s().startSending(answered);
    s().setAside();
    assert.equal(s().finishSending(answered, null), true);
    s().showProject("/a");
    assert.equal(s().text, "");
    assert.equal(s().failure, null);
    for (const [finish, text] of [
      [(w: WaitingMessage) => s().finishWaiting(w), ""],
      [(w: WaitingMessage) => s().returnWaiting(w, "refused"), "hello"],
    ] as const) {
      s().reset();
      const waiting = open(2);
      s().setText("hello");
      s().setWaiting(waiting);
      s().setAside();
      finish(waiting);
      s().showProject("/a");
      assert.equal(s().text, text);
      assert.equal(s().failure, text ? "refused" : null);
    }
  });

  test("failureText gives the core's reason, and says when nobody knows whether a message went out", () => {
    assert.equal(failureText("send", new CoreError("AssistantError", "the agent is not ready", 400)), "the agent is not ready");
    assert.equal(failureText("start", new CoreError("AssistantError", "agent command not found", 400)), "agent command not found");
    const lost = new CoreError("NetworkError", "Failed to fetch", 0);
    assert.match(failureText("send", lost), /may have reached the agent/);
    assert.match(failureText("start", lost), /was not sent/);
    assert.match(failureText("send", undefined), /not sent/);
    assert.match(failureText("start", new Error("")), /could not be started/);
  });

  test("a message shown in the conversation by its core-echoed clientId is not named as unsaved", () => {
    const id1 = newClientMessageId();
    const id2 = newClientMessageId();
    assert.match(id1, /^[A-Za-z0-9._-]{1,64}$/);
    assert.notEqual(id1, id2);

    // Strictly matches kind === "user" and the exact clientId; never by text or non-user entries.
    assert.equal(isMessageReceived(id1, undefined), false);
    assert.equal(isMessageReceived(null, [{ kind: "user", clientId: id1 }]), false);
    assert.equal(isMessageReceived(id1, [{ kind: "user", clientId: null }]), false);
    assert.equal(isMessageReceived(id1, [{ kind: "user", clientId: id2 }]), false);
    assert.equal(isMessageReceived(id1, [{ kind: "agent", clientId: id1 }]), false);
    assert.equal(isMessageReceived(id1, [{ kind: "user", clientId: id1 }]), true);

    // Normal send: named until the core echoes its clientId; once echoed, not named if box is unchanged.
    const sending = { clientId: id1, sent: composerSnapshot("hello", [cutChip]) };
    const unreceived = [{ kind: "user" as const, clientId: null }, { kind: "user" as const, clientId: id2 }];
    const received = [...unreceived, { kind: "user" as const, clientId: id1 }];

    assert.equal(hasUnsentComposerDraft({ text: "hello", chips: [cutChip], waiting: null, sending }, undefined), true);
    assert.equal(hasUnsentComposerDraft({ text: "hello", chips: [cutChip], waiting: null, sending }, unreceived), true);
    assert.equal(hasUnsentComposerDraft({ text: "hello", chips: [cutChip], waiting: null, sending }, received), false);

    // Newer text typed while sending still counts as unsent; the received send itself no longer counts as open.
    assert.equal(hasUnsentComposerDraft({ text: "hello newer", chips: [cutChip], waiting: null, sending }, received), true);
    assert.equal(hasOpenSend({ text: "hello newer", chips: [cutChip], sending }, unreceived), true);
    assert.equal(hasOpenSend({ text: "hello newer", chips: [cutChip], sending }, received), false);

    // If the send fails after its entry was seen, sending becomes null and the text in the box counts again.
    assert.equal(hasUnsentComposerDraft({ text: "hello", chips: [cutChip], waiting: null, sending: null }, received), true);

    // Waiting first message: only excluded once asked AND echoed by its clientId.
    const waiting: WaitingMessage = { clientId: id1, opening: "op-1", message: sampleMessage, instance: 2, sent: sampleSent };
    assert.equal(hasUnreceivedWaiting({ waiting: null, asked: null }, received), false);
    assert.equal(hasUnreceivedWaiting({ waiting, asked: null }, received), true, "not yet sent to the core");
    assert.equal(hasUnreceivedWaiting({ waiting, asked: waiting }, unreceived), true, "not yet echoed");
    assert.equal(hasUnreceivedWaiting({ waiting, asked: waiting }, received), false, "echoed by core");
  });

  test("clearing the entry list while a send is open keeps the seen clientId until that send ends, never leaking to the next", () => {
    const id1 = newClientMessageId();
    const id2 = newClientMessageId();
    const seen = { current: null as string | null };
    const sending1 = { clientId: id1, sent: composerSnapshot("first", []) };
    const sending2 = { clientId: id2, sent: composerSnapshot("second", []) };
    const waiting1: WaitingMessage = { clientId: id1, opening: "op-1", message: sampleMessage, instance: 2, sent: sampleSent };

    assert.equal(activeSendClientId({ sending: sending1, waiting: null, asked: null }), id1);
    assert.equal(activeSendClientId({ sending: null, waiting: waiting1, asked: null }), null);
    assert.equal(activeSendClientId({ sending: null, waiting: waiting1, asked: waiting1 }), id1);

    // Before echo: not seen.
    assert.equal(trackReceivedSend(seen, id1, []), false);
    // Echoed by core: seen.
    assert.equal(trackReceivedSend(seen, id1, [{ kind: "user", clientId: id1 }]), true);
    // Project switch clears the entry list before reset(): still remembered for this open send.
    assert.equal(trackReceivedSend(seen, id1, []), true);
    assert.equal(trackReceivedSend(seen, id1, undefined), true);

    // Send fails or ends (openId becomes null): memory clears so the text in the box is named again.
    assert.equal(trackReceivedSend(seen, null, [{ kind: "user", clientId: id1 }]), false);
    assert.equal(seen.current, null);

    // Next message starts: memory from id1 never reaches id2.
    assert.equal(trackReceivedSend(seen, sending2.clientId, [{ kind: "user", clientId: id1 }]), false);
    assert.equal(trackReceivedSend(seen, sending2.clientId, [{ kind: "user", clientId: id2 }]), true);
  });

  test("quitting still names an in-flight message whose entry was seen, while New, Close and Open do not", () => {
    const id1 = newClientMessageId();
    const sending = { clientId: id1, sent: composerSnapshot("hello", [cutChip]) };
    const waiting: WaitingMessage = { clientId: id1, opening: "op-1", message: sampleMessage, instance: 2, sent: sampleSent };

    assert.equal(receivedSendQuitDraft({ text: "hello", chips: [cutChip], sending, waiting: null, asked: null }, false), null);
    assert.equal(receivedSendQuitDraft({ text: "hello", chips: [cutChip], sending: null, waiting: null, asked: null }, true), null);

    const unchanged = receivedSendQuitDraft({ text: "hello", chips: [cutChip], sending, waiting: null, asked: null }, true);
    assert.equal(unchanged?.label, ASSISTANT_DRAFT_LABEL);

    const edited = receivedSendQuitDraft({ text: "hello newer", chips: [cutChip], sending, waiting: null, asked: null }, true);
    assert.equal(edited?.label, ASSISTANT_SENDING_LABEL);

    const first = receivedSendQuitDraft({ text: "hello", chips: [], sending: null, waiting, asked: waiting }, true);
    assert.equal(first?.label, ASSISTANT_WAITING_LABEL);

    // Registered as quitOnly: only quitting names it, never New, Close or Open.
    const unregister = registerDraft({
      label: unchanged!.label,
      content: unchanged!.content,
      projectOnly: true,
      leaveOnly: true,
      quitOnly: true,
    });
    try {
      assert.equal(wouldLose("quit"), true, "quitting still names an echoed send while its request waits");
      assert.equal(wouldLose("new"), false);
      assert.equal(wouldLose("close"), false);
      assert.equal(wouldLose("open"), false);
    } finally {
      unregister();
    }
  });
});
