import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { wouldLose } from "../../src/frame/leaving.ts";
import { type DraftSave, draftSnapshot, draftsChangedSince, registerDraft, wrapDraft } from "../../src/state/projectDrafts.ts";

const labels = (drafts: DraftSave[]) => drafts.map((draft) => draft.label);

describe("draftsChangedSince", () => {
  const drop: (() => void)[] = [];
  afterEach(() => drop.splice(0).forEach((off) => off()));
  /** A draft whose content can change, like an editor's. */
  const editor = (label: string, content: unknown[]) => {
    const draft = { label, content };
    drop.push(registerDraft(draft));
    return draft;
  };

  test("names what is new or holds something else, not what stayed or is gone", () => {
    const intent = editor("intent", ["a"]);
    editor("mask", [1, 2]);
    const gone = registerDraft({ label: "gone" });
    const before = draftSnapshot();
    gone();
    assert.deepEqual(labels(draftsChangedSince(before)), []);
    intent.content = ["a", "b"];
    editor("splits", []);
    assert.deepEqual(labels(draftsChangedSince(before)), ["intent", "splits"]);
    intent.content = ["a"]; // typed back
    assert.deepEqual(labels(draftsChangedSince(before)), ["splits"]);
  });

  test("a job that merely runs is no draft to lose", () => {
    const before = draftSnapshot();
    drop.push(registerDraft());
    assert.deepEqual(draftsChangedSince(before), []);
  });

  test("wrapDraft preserves the projectOnly, leaveOnly and quitOnly scope flags", () => {
    const plain = wrapDraft({ current: { label: "intent", content: ["a"] } });
    assert.equal(plain.projectOnly, undefined);
    assert.equal(plain.leaveOnly, undefined);
    assert.equal(plain.quitOnly, undefined);
    assert.equal(wrapDraft({ current: { label: "kept", quitOnly: true } }).quitOnly, true);

    const chat = wrapDraft({ current: { label: "the assistant message (Send)", content: ["hello"], projectOnly: true, leaveOnly: true } });
    assert.equal(chat.projectOnly, true);
    assert.equal(chat.leaveOnly, true);
    assert.equal(chat.label, "the assistant message (Send)");
    assert.deepEqual(chat.content, ["hello"]);
  });

  test("a draft that only quitting loses from now on is no change, but the other way round it is", () => {
    const held = { label: "a message", content: ["hello"], quitOnly: false };
    drop.push(registerDraft(wrapDraft({ current: held })));
    const told = draftSnapshot();
    assert.equal(wouldLose("new"), true);

    held.quitOnly = true;
    assert.deepEqual(draftsChangedSince(told), [], "what the user was told still counts");
    assert.deepEqual([wouldLose("new"), wouldLose("close"), wouldLose("open"), wouldLose("quit")], [false, false, false, true]);

    // Nobody named it when New went on then, so New must not take it once it can be lost again.
    const unnamed = draftSnapshot();
    held.quitOnly = false;
    assert.equal(draftsChangedSince(unnamed).length, 1);
    assert.equal(wouldLose("new"), true);
  });
});
