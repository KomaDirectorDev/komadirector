import { CoreError } from "@komadirector/core-client";
import { type Mutation, MutationCache, QueryClient } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  ASSISTANT_MUTATION, INTENT_MUTATION, LONG_EDIT_MUTATION, PROMPT_MUTATION, type SaveCheck, keptTextStopsRestart, saveReport, settleProjectEdits,
} from "../../src/frame/saveCheck.ts";
import { applyTracker, hasProjectDrafts, registerDraft, trackProjectEdit } from "../../src/state/projectDrafts.ts";
import { SPLITS_CONFLICT, SPLITS_CONFLICT_MESSAGE, applyThrownError } from "../../src/workspaces/arrange/splits.ts";

const tick = (ms = 20) => new Promise((resolve) => setTimeout(resolve, ms));

/** A project on opening "a" with a real mutation cache; `edit` starts a request the test answers. */
function project() {
  const cache = new MutationCache();
  const client = new QueryClient({ mutationCache: cache });
  let opening: string | undefined = "a";
  const listeners = new Set<() => void>();
  const check: SaveCheck = {
    mutations: cache,
    opening: "a",
    openingNow: () => opening,
    onOpeningChange: (changed) => {
      listeners.add(changed);
      return () => listeners.delete(changed);
    },
  };
  return {
    check,
    switchTo(next: string) {
      opening = next;
      for (const changed of listeners) changed();
    },
    edit(variables: object = { opening: "a" }, mutationKey?: readonly string[]) {
      let answer!: () => void;
      let fail!: (error: Error) => void;
      const gate = new Promise<void>((resolve, reject) => ((answer = resolve), (fail = reject)));
      const mutation: Mutation<void, Error, object> = cache.build(client, { mutationFn: () => gate, ...(mutationKey && { mutationKey }) });
      const done = mutation.execute(variables);
      done.catch(() => undefined);
      return { answer, fail, done };
    },
  };
}

/** Whether `promise` is still waiting after a short time. */
const waiting = async (promise: Promise<unknown>) => (await Promise.race([promise.then(() => false), tick().then(() => true)]));

describe("settleProjectEdits", () => {
  test("with nothing on its way and no draft it is done at once", async () => {
    assert.deepEqual(await settleProjectEdits(project().check), { kind: "done", unapplied: [] });
  });

  test("the restart for an update names text kept for another project, apart from unsaved work in this one", () => {
    assert.equal(keptTextStopsRestart(false), null);
    assert.equal(keptTextStopsRestart(true), null, "the shell says it, as before");
    const label = 'the assistant message kept for the project "A"';
    const dropKept = registerDraft({ label, projectOnly: true, leaveOnly: true, quitOnly: true });
    try {
      assert.equal(hasProjectDrafts(), false, "nothing of the open project is unsaved");
      assert.equal(keptTextStopsRestart(hasProjectDrafts()), `Not applied yet, so not saved: ${label}.`);
      const dropIntent = registerDraft({ label: "the intent (Save intent)" });
      try {
        assert.equal(hasProjectDrafts(), true);
        assert.equal(
          keptTextStopsRestart(hasProjectDrafts()),
          `Save or discard project changes before restarting. Not applied yet, so not saved: ${label}.`,
        );
      } finally {
        dropIntent();
      }
    } finally {
      dropKept();
    }
  });

  test("leaveOnly drafts (assistant chat messages) are not reported by Save", async () => {
    const dropChat = registerDraft({ label: "the assistant message (Send)", projectOnly: true, leaveOnly: true });
    try {
      assert.deepEqual(await settleProjectEdits(project().check), { kind: "done", unapplied: [] });
      const dropIntent = registerDraft({ label: "the intent (Save intent)" });
      try {
        assert.deepEqual(await settleProjectEdits(project().check), { kind: "done", unapplied: ["the intent (Save intent)"] });
      } finally {
        dropIntent();
      }
    } finally {
      dropChat();
    }
  });

  test("waits for every edit, also one started meanwhile, and only then is done", async () => {
    const p = project();
    const first = p.edit();
    const result = settleProjectEdits(p.check);
    assert.equal(await waiting(result), true);
    const second = p.edit();
    first.answer();
    assert.equal(await waiting(result), true);
    second.answer();
    assert.deepEqual(await result, { kind: "done", unapplied: [] });
  });

  test("one failed edit among others is reported, never done", async () => {
    const p = project();
    const [bad, good] = [p.edit(), p.edit()];
    const result = settleProjectEdits(p.check);
    bad.fail(new Error("cannot save project.json: No space left on device"));
    assert.equal(await waiting(result), true, "the other edit is still on its way");
    good.answer();
    const outcome = await result;
    assert.equal(outcome.kind, "failed");
    assert.match(outcome.kind === "failed" ? outcome.error.message : "", /No space left/);
  });

  test("a failed prompt save superseded by a newer successful prompt save for the same gap and field is not reported", async () => {
    const p = project();
    const first = p.edit({ opening: "a", after: "c1", before: "c2", text: "old" }, PROMPT_MUTATION);
    const second = p.edit({ opening: "a", after: "c1", before: "c2", text: "new" }, PROMPT_MUTATION);
    const result = settleProjectEdits(p.check);
    first.fail(new Error("transient write error"));
    second.answer();
    assert.deepEqual(await result, { kind: "done", unapplied: [] });
  });

  test("a failed prompt save for text is still reported when only negative prompt succeeds", async () => {
    const p = project();
    const first = p.edit({ opening: "a", after: "c1", before: "c2", text: "old" }, PROMPT_MUTATION);
    const second = p.edit({ opening: "a", after: "c1", before: "c2", negative: "blurry" }, PROMPT_MUTATION);
    const result = settleProjectEdits(p.check);
    first.fail(new Error("text failed"));
    second.answer();
    const outcome = await result;
    assert.equal(outcome.kind, "failed");
    assert.match(outcome.kind === "failed" ? outcome.error.message : "", /text failed/);
  });

  test("a failed intent save superseded by a retry that succeeds for the same gap is not reported", async () => {
    const p = project();
    const first = p.edit({ opening: "a", after: "c1", before: "c2" }, INTENT_MUTATION);
    const second = p.edit({ opening: "a", after: "c1", before: "c2" }, INTENT_MUTATION);
    const result = settleProjectEdits(p.check);
    first.fail(new Error("intent conflict"));
    second.answer();
    assert.deepEqual(await result, { kind: "done", unapplied: [] });
  });

  test("Save stops waiting and returns timed-out when a non-long request hangs", async () => {
    const p = project();
    const hung = p.edit();
    const outcome = await settleProjectEdits({ ...p.check, timeoutMs: 80 });
    assert.deepEqual(outcome, { kind: "timed-out" });
    hung.answer();
  });

  test("a long edit pauses the Save timeout until it finishes, then Save succeeds", async () => {
    const p = project();
    const slow = p.edit({ opening: "a" }, LONG_EDIT_MUTATION);
    const result = settleProjectEdits({ ...p.check, timeoutMs: 60 });
    await tick(120);
    assert.equal(await waiting(result), true, "timeout does not fire while a long edit is pending");
    slow.answer();
    assert.deepEqual(await result, { kind: "done", unapplied: [] });
  });

  test("a hanging edit after a long edit finishes times out after timeoutMs", async () => {
    const p = project();
    const slow = p.edit({ opening: "a" }, LONG_EDIT_MUTATION);
    const hung = p.edit({ opening: "a" }, PROMPT_MUTATION);
    const result = settleProjectEdits({ ...p.check, timeoutMs: 60 });
    await tick(90);
    assert.equal(await waiting(result), true, "still waiting while the long edit runs");
    slow.answer();
    assert.deepEqual(await result, { kind: "timed-out" });
    hung.answer();
  });

  test("a draft whose commit failed and was then unregistered by a newer save is not reported", async () => {
    const p = project();
    const later = p.edit({ opening: "a", after: "c1", before: "c2", text: "second" }, PROMPT_MUTATION);
    const remove = registerDraft({
      label: "the prompt",
      commit: () => Promise.reject(new Error("first commit failed")),
    });
    const result = settleProjectEdits(p.check);
    await tick();
    remove();
    later.answer();
    assert.deepEqual(await result, { kind: "done", unapplied: [] });
  });

  test("a draft whose commit failed and stays registered is still reported when another edit succeeds", async () => {
    const p = project();
    const other = p.edit({ opening: "a" });
    const remove = registerDraft({
      label: "the prompt",
      commit: () => Promise.reject(new Error("disk full")),
    });
    const result = settleProjectEdits(p.check);
    await tick();
    other.answer();
    const outcome = await result;
    remove();
    assert.equal(outcome.kind, "failed");
    assert.equal(outcome.kind === "failed" ? outcome.error.message : "", "disk full");
  });

  test("waits for a queued timeline edit that has not sent its request yet", async () => {
    const finish = trackProjectEdit();
    const result = settleProjectEdits(project().check);
    assert.equal(await waiting(result), true);
    finish();
    assert.equal((await result).kind, "done");
  });

  test("the project changed while waiting: the outcome is 'switched', whatever the late answer says", async () => {
    for (const late of ["answer", "fail"] as const) {
      const p = project();
      const edit = p.edit();
      const result = settleProjectEdits(p.check);
      await tick();
      p.switchTo("b");
      assert.deepEqual(await result, { kind: "switched" }, "it does not wait for the old project's request");
      if (late === "answer") edit.answer();
      else edit.fail(new Error("late"));
    }
  });

  test("requests that change no project (settings, the assistant) and another opening's are not waited for", async () => {
    const p = project();
    p.edit({ value: "dark" });
    p.edit({ opening: "a" }, ASSISTANT_MUTATION);
    p.edit({ opening: "old" });
    assert.equal((await settleProjectEdits(p.check)).kind, "done");
  });

  test("a typed draft is saved first and its request waited for", async () => {
    const p = project();
    let sent: ReturnType<typeof p.edit> | undefined;
    const remove = registerDraft({ label: "the prompt", commit: () => {
      sent = p.edit();
      return sent.done.then(remove);
    } });
    const result = settleProjectEdits(p.check);
    assert.equal(await waiting(result), true);
    sent!.answer();
    assert.deepEqual(await result, { kind: "done", unapplied: [] });
  });

  test("a draft whose save fails is the failure", async () => {
    const p = project();
    const remove = registerDraft({ label: "the prompt", commit: () => Promise.reject(new Error("disk full")) });
    const outcome = await settleProjectEdits(p.check);
    remove();
    assert.equal(outcome.kind === "failed" && outcome.error.message, "disk full");
  });

  test("a draft with its own button is named, once, and not applied", async () => {
    const removes = [registerDraft({ label: "the intent" }), registerDraft({ label: "the intent" }), registerDraft({ label: "the mask" })];
    const outcome = await settleProjectEdits(project().check);
    for (const remove of removes) remove();
    assert.deepEqual(outcome, { kind: "done", unapplied: ["the intent", "the mask"] });
  });

  test("a draft that stays unsaved without an error is named rather than called saved", async () => {
    const remove = registerDraft({ label: "the prompt", commit: () => undefined });
    const outcome = await settleProjectEdits(project().check);
    remove();
    assert.deepEqual(outcome, { kind: "done", unapplied: ["the prompt"] });
  });

  test("the update guard still counts every kind of draft", () => {
    assert.equal(hasProjectDrafts(), false);
    for (const add of [() => registerDraft(), () => registerDraft({ label: "x" }), trackProjectEdit]) {
      const remove = add();
      assert.equal(hasProjectDrafts(), true);
      remove();
      assert.equal(hasProjectDrafts(), false);
    }
  });
});

describe("saveReport", () => {
  test("Saved only when nothing is left; otherwise it says what is", () => {
    assert.deepEqual(saveReport([], 0), { text: "Saved.", saved: true });
    assert.deepEqual(saveReport(["the intent (Save intent)", "the mask (Regenerate)"], 0), {
      text: "Not applied yet, so not saved: the intent (Save intent), the mask (Regenerate).",
      saved: false,
    });
    assert.deepEqual(saveReport([], 1), { text: "1 job result is not saved. Open Jobs and choose Save results again.", saved: false });
    const both = saveReport(["the intent (Save intent)"], 2);
    assert.equal(both.saved, false);
    assert.match(both.text, /the intent.*2 job results are not saved/);
  });
});

describe("settleProjectEdits when a field goes away", () => {
  const leaving = { timeoutMs: 100 };

  test("waits for the typed text only, not for another edit such as an import", async () => {
    const p = project();
    const edit = p.edit(); // never answered here
    let saved!: () => void;
    const drop = registerDraft({ label: "a prompt", commit: () => new Promise<void>((resolve) => (saved = resolve)).then(() => drop()) });
    const result = settleProjectEdits(p.check, { timeoutMs: 5_000 });
    assert.equal(await waiting(result), true);
    saved();
    assert.equal((await result).kind, "done");
    edit.answer();
  });

  test("an apply under way is waited for; refused, it is the failure although nothing is under way any more", async () => {
    for (const refused of [false, true]) {
      const applies = applyTracker();
      let end!: () => void;
      const work = applies.track(new Promise<void>((resolve, reject) => {
        end = () => (refused ? reject(new Error("No space left")) : resolve());
      }).then(() => drop()));
      work.catch(() => undefined);
      const drop = registerDraft({
        label: "the splits",
        get commit() {
          return applies.pending() && (() => applies.pending());
        },
      });
      const result = settleProjectEdits(project().check, { timeoutMs: 5_000 });
      assert.equal(await waiting(result), true);
      end();
      const outcome = await result;
      assert.equal(outcome.kind === "failed" ? outcome.error.message : outcome.kind, refused ? "No space left" : "done");
      assert.equal(applies.pending(), undefined);
      drop();
    }
  });

  test("a save that is not answered in time fails; the draft is still there", async () => {
    const drop = registerDraft({ label: "a prompt", commit: () => new Promise<void>(() => {}) });
    try {
      const outcome = await settleProjectEdits(project().check, leaving);
      assert.equal(outcome.kind === "failed" ? outcome.error.message : outcome.kind, "The core did not answer in time");
      assert.equal(hasProjectDrafts(), true);
    } finally {
      drop();
    }
  });

  test("a refused save is reported; a draft that cannot be saved is named", async () => {
    const refused = registerDraft({ label: "a prompt", commit: () => Promise.reject(new Error("No space left")) });
    const outcome = await settleProjectEdits(project().check, leaving);
    refused();
    assert.equal(outcome.kind === "failed" ? outcome.error.message : outcome.kind, "No space left");
    const half = registerDraft({ label: "a length", commit: () => undefined });
    assert.deepEqual(await settleProjectEdits(project().check, leaving), { kind: "done", unapplied: ["a length"] });
    half();
  });

  test("Save and leaving both report the editor's plain conflict message rather than the raw core error", async () => {
    for (const limits of [undefined, { timeoutMs: 5_000 }] as const) {
      const p = project();
      const applies = applyTracker();
      const edit = p.edit();
      const raw = new CoreError(SPLITS_CONFLICT, "the saved splits of this page changed meanwhile; nothing was saved", 409);
      const tracked = applies.track(
        edit.done.catch((err: unknown) => {
          throw applyThrownError(err);
        }),
      );
      tracked.catch(() => undefined);
      const drop = registerDraft({
        label: "the page splits (Apply splits)",
        get commit() {
          return applies.pending() && (() => applies.pending());
        },
      });
      try {
        const result = settleProjectEdits(p.check, limits);
        assert.equal(await waiting(result), true);
        edit.fail(raw);
        const outcome = await result;
        assert.equal(outcome.kind, "failed");
        assert.equal(outcome.error.message, SPLITS_CONFLICT_MESSAGE);
        assert.equal(outcome.error.cause, raw);
      } finally {
        drop();
      }
    }
  });

  test("Save with two failures names the edit that started first, swapping only a matching cause", async () => {
    for (const importFirst of [true, false]) {
      const p = project();
      const applies = applyTracker();
      const importEdit = importFirst ? p.edit() : undefined;
      const applyEdit = p.edit();
      const laterImport = importFirst ? undefined : p.edit();
      const firstImport = importEdit ?? laterImport!;
      const rawConflict = new CoreError(SPLITS_CONFLICT, "the saved splits of this page changed meanwhile; nothing was saved", 409);
      const tracked = applies.track(
        applyEdit.done.catch((err: unknown) => {
          throw applyThrownError(err);
        }),
      );
      tracked.catch(() => undefined);
      const drop = registerDraft({
        label: "the page splits (Apply splits)",
        get commit() {
          return applies.pending() && (() => applies.pending());
        },
      });
      try {
        const result = settleProjectEdits(p.check);
        assert.equal(await waiting(result), true);
        applyEdit.fail(rawConflict);
        firstImport.fail(new Error("No space left on device"));
        const outcome = await result;
        assert.equal(outcome.kind, "failed");
        assert.equal(outcome.error.message, importFirst ? "No space left on device" : SPLITS_CONFLICT_MESSAGE);
      } finally {
        drop();
      }
    }
  });
});
