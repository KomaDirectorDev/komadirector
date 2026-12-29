import { createCoreClient } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { coreKey, settingKeyOf } from "../../src/core/coreLaunch.ts";
import { settingWritesAnswered, settingWritesPending, writeSettingInOrder } from "../../src/core/settingWrites.ts";
import { DO_IT_AGAIN, askAgainText, closeHeldBy, coversAll, reasonToStay, wouldLose } from "../../src/frame/leaving.ts";
import { draftSnapshot, registerDraft } from "../../src/state/projectDrafts.ts";

const ONE = "1 job result is not saved. Open Jobs and choose Save results again.";
const TWO = "2 job results are not saved. Open Jobs and choose Save results again.";

describe("leaving with job results that are not saved", () => {
  const drop: (() => void)[] = [];
  afterEach(() => drop.splice(0).forEach((off) => off()));
  const quit = (...ids: string[]) => ({ kind: "quit" as const, results: () => ids });

  test("stops, naming how many there are and where to save them", () => {
    assert.equal(reasonToStay(quit("a"), null), ONE);
    assert.equal(reasonToStay(quit("a", "b"), null), TWO);
    assert.equal(reasonToStay(quit(), null), null);
  });

  test("they are named after what is not applied, and after text that was not saved", () => {
    drop.push(registerDraft({ label: "the mask" }));
    assert.equal(reasonToStay(quit("a"), null), `Not applied yet, so not saved: the mask. ${ONE}`);
    assert.equal(
      reasonToStay(quit("a"), { kind: "failed", error: new Error("The disk is full.") }),
      `Not saved: The disk is full. Still only on screen: the mask. ${ONE}`,
    );
  });

  test("New, Open and Close stop for them like quitting", () => {
    for (const kind of ["new", "open", "close"] as const) assert.equal(reasonToStay({ ...quit("a"), kind }, null), ONE);
  });

  test("asking again is told from saving the results again", () => {
    assert.equal(askAgainText("close", 1, 1), "Close again to leave without saving it.");
    assert.equal(askAgainText("quit", 2, 1), "Close again to leave without saving them.");
    assert.equal(askAgainText("new", 1, 1), "Choose New again to leave without saving it.");
    assert.equal(askAgainText("open", 2, 2), "Choose the same project command again to leave without saving them.");
    assert.equal(askAgainText("close", 1, 0), DO_IT_AGAIN, "nothing but drafts: as before");
  });

  test("a question about an untitled project comes first; a move within the project loses none", () => {
    assert.equal(reasonToStay({ ...quit("a"), asksNext: () => true }, null), null);
    assert.equal(reasonToStay({ kind: "workspace" }, null), null);
  });

  test("asking again gives up the results named before, not a new one", () => {
    const told = { drafts: draftSnapshot(), results: ["a", "b"] };
    assert.equal(coversAll(told, ["a", "b"]), true);
    assert.equal(coversAll(told, ["b"]), true, "one was saved meanwhile");
    assert.equal(coversAll(told, ["a", "c"]), false, "a new one, though the number is the same");
    assert.equal(coversAll(null, []), false);
    drop.push(registerDraft({ label: "typed since" }));
    assert.equal(coversAll(told, ["a"]), false);
  });
});

describe("leaving with text kept for a project that is not open", () => {
  test("only quitting loses it: a switch, a restart and a move do not stop for it", () => {
    const off = registerDraft({ label: "kept for A", projectOnly: true, leaveOnly: true, quitOnly: true });
    try {
      assert.equal(reasonToStay({ kind: "quit" }, null), "Not applied yet, so not saved: kept for A.");
      assert.equal(wouldLose("quit"), true);
      for (const kind of ["new", "open", "close", "restart", "workspace", "view"] as const) {
        assert.equal(reasonToStay({ kind }, null), null, kind);
        assert.equal(wouldLose(kind), false, kind);
      }
    } finally {
      off();
    }
  });
});

describe("what holds back a window that closes", () => {
  const nothing = { unsavedProject: false, unsavedInput: false, settingsOnTheirWay: false, unfinishedJobs: false, unsavedResults: false };

  test("nothing lets it close, and each condition alone holds it back by its own name", () => {
    assert.deepEqual(closeHeldBy(nothing), []);
    const keys = Object.keys(nothing) as (keyof typeof nothing)[];
    const names = keys.map((key) => closeHeldBy({ ...nothing, [key]: true }));
    assert.deepEqual(names, [
      ["an untitled project with content"], ["input that is not saved"], ["settings on their way"], ["unfinished jobs"], ["job results that are not saved"],
    ]);
  });

  test("all that are so are named", () => {
    assert.deepEqual(closeHeldBy({ ...nothing, settingsOnTheirWay: true, unfinishedJobs: true }), ["settings on their way", "unfinished jobs"]);
  });

  test("a setting on its way holds it back until the core answers", async () => {
    const held = () => closeHeldBy({ ...nothing, settingsOnTheirWay: settingWritesPending() });
    let answer = (): void => {};
    const key = settingKeyOf(coreKey(createCoreClient({ baseUrl: "http://127.0.0.1:1", token: "test" })), "ui.projectViews");
    const write = writeSettingInOrder(key, () => new Promise<void>((resolve) => (answer = resolve)));
    assert.deepEqual(held(), ["settings on their way"]);
    answer();
    await write;
    assert.equal(await settingWritesAnswered(1_000), true);
    assert.deepEqual(held(), []);
  });
});
