import assert from "node:assert/strict";
import { test } from "node:test";
import {
  type KeyMove, type TypedOffsets, goneKeyOffsets, keepOffset, liveOffsets, offsetConflictShown, offsetsAfterFailedMove, offsetsAfterMove, offsetsLabel, takeSavedOffset, typeOffset, unappliedOffsets,
} from "../../src/workspaces/fill/keyOffsets.ts";

const saved = (offsets: Record<string, number>) => Object.entries(offsets).map(([id, timeFrames]) => ({ id, timeFrames }));
const type = (typed: TypedOffsets, id: string, timeFrames: number, text: string) => typeOffset(typed, { id, timeFrames }, text);
const move: KeyMove = { keyId: "k1", from: 3, to: 5 };

test("every key has its own typed offset, and one typed back to the saved one is nothing to apply", () => {
  const typed = type(type(type({}, "k1", 3, "5"), "k2", 3, "4"), "k3", 3, "3");
  assert.deepEqual(unappliedOffsets(typed, null), ["k1", "k2"]);
  assert.equal(liveOffsets(typed, saved({ k1: 3, k2: 3, k3: 3 }), 1, null), typed);
  assert.deepEqual(unappliedOffsets(type(typed, "k1", 3, "3"), null), ["k2"]);
  assert.deepEqual(unappliedOffsets(type({}, "k1", 3, ""), null), ["k1"], "an emptied field is a change too");
});

test("a Move applies only its own key's offset", () => {
  const typed = type(type({}, "k1", 3, "5"), "k2", 3, "4");
  assert.deepEqual(unappliedOffsets(typed, move), ["k1", "k2"], "not in the project before the answer");
  assert.deepEqual(liveOffsets(typed, saved({ k1: 5, k2: 3 }), 2, move), typed, "the event came before the answer");
  const after = offsetsAfterMove(typed, move, typed.k1, 2);
  assert.deepEqual(after, { k2: { text: "4", on: 3 } });
  assert.equal(liveOffsets(after, saved({ k1: 5, k2: 3 }), 2, null), after);
});

test("an offset typed on after Move stays on the version of that Move only", () => {
  const sent = type({}, "k1", 3, "5");
  const back = type(sent, "k1", 3, "3");
  assert.deepEqual(unappliedOffsets(back, move), ["k1"], "3 is a change again once 5 is saved");
  const after = offsetsAfterMove(back, move, sent.k1, 7);
  assert.deepEqual(after, { k1: { text: "3", on: 5, since: 7 } });
  assert.deepEqual(unappliedOffsets(after, null), ["k1"]);
  assert.equal(liveOffsets(after, saved({ k1: 3 }), 6, null), after, "the page does not show the answer yet");
  assert.equal(liveOffsets(after, saved({ k1: 5 }), 7, null), after);
  assert.deepEqual(liveOffsets(after, saved({ k1: 4 }), 8, null), { k1: { text: "3", on: 5, savedChanged: true } }, "moved again elsewhere");
  const movedToTyped = liveOffsets(after, saved({ k1: 3 }), 8, null);
  assert.equal(offsetConflictShown(movedToTyped.k1, 3), false, "moved elsewhere to what was typed: banner hidden");
  assert.deepEqual(unappliedOffsets(movedToTyped, null, saved({ k1: 3 })), [], "nothing unapplied while equal to saved");
});

test("an offset stays and waits for the user's choice once its key was moved by something else", () => {
  const typed = type(type({}, "k1", 3, "5"), "k2", 3, "4");
  const moved = saved({ k1: 6, k2: 3 });
  const asked = liveOffsets(typed, moved, 2, null);
  assert.deepEqual(asked, { k1: { text: "5", on: 3, savedChanged: true }, k2: typed.k2 });
  assert.equal(liveOffsets(asked, moved, 2, null), asked, "asked once");
  assert.deepEqual(unappliedOffsets(asked, null), ["k1", "k2"], "leaving still names it");

  const kept = keepOffset(asked, { id: "k1", timeFrames: 6 });
  assert.deepEqual(kept, { k1: { text: "5", on: 6 }, k2: typed.k2 });
  assert.equal(liveOffsets(kept, moved, 2, null), kept);
  assert.deepEqual(unappliedOffsets(kept, null), ["k1", "k2"], "keeping it applies nothing");
  assert.equal(liveOffsets(kept, saved({ k1: 7, k2: 3 }), 3, null).k1?.savedChanged, true, "moved again: asked again");
  assert.equal(keepOffset(typed, { id: "k3", timeFrames: 6 }), typed);

  assert.deepEqual(takeSavedOffset(asked, "k1"), { k2: typed.k2 });
});

test("the conflict banner hides when the saved offset is what was typed, and clears when it returns or nothing was changed", () => {
  const typed = type({}, "k1", 3, "5");
  const sameAsTyped = liveOffsets(typed, saved({ k1: 5 }), 2, null);
  assert.equal(sameAsTyped.k1?.savedChanged, true, "savedChanged stays recorded until the user chooses");
  assert.equal(offsetConflictShown(sameAsTyped.k1, 5), false, "banner hidden while equal to saved");
  assert.deepEqual(unappliedOffsets(sameAsTyped, null, saved({ k1: 5 })), [], "nothing unapplied while equal to saved");
  assert.deepEqual(liveOffsets(type({}, "k1", 3, "3"), saved({ k1: 6 }), 2, null), {}, "typed back before");
  assert.deepEqual(liveOffsets(typed, saved({ k2: 3 }), 2, null), {}, "the key is gone");
  const asked = liveOffsets(typed, saved({ k1: 6 }), 2, null);
  const nowFive = liveOffsets(asked, saved({ k1: 5 }), 3, null);
  assert.equal(offsetConflictShown(nowFive.k1, 5), false);
  assert.deepEqual(unappliedOffsets(nowFive, null, saved({ k1: 5 })), []);
  assert.deepEqual(liveOffsets(asked, saved({ k1: 3 }), 3, null), typed, "back where it was: Move works as before");
});

test("what is typed on before the choice stays typed, also an empty field and the old saved offset", () => {
  const asked = liveOffsets(type({}, "k1", 3, ""), saved({ k1: 6 }), 2, null);
  assert.equal(asked.k1?.savedChanged, true, "an emptied field is an edit, not a 0");
  assert.equal(liveOffsets(type({}, "k1", 3, ""), saved({ k1: 0 }), 2, null).k1?.savedChanged, true);
  const on = type(asked, "k1", 6, "3"); // on the way to 35, for example
  assert.deepEqual(on, { k1: { text: "3", on: 3, savedChanged: true } });
  assert.equal(liveOffsets(on, saved({ k1: 6 }), 2, null), on);
  assert.deepEqual(unappliedOffsets(on, null), ["k1"]);
});

test("the user is not asked about a key while its own Move is under way, but once it is refused", () => {
  const typed = type({}, "k1", 3, "5");
  assert.equal(liveOffsets(typed, saved({ k1: 6 }), 2, move), typed);
  assert.equal(liveOffsets(typed, saved({ k1: 6 }), 2, null).k1?.savedChanged, true);
  assert.equal(liveOffsets(typed, saved({ k1: 6 }), 2, { ...move, keyId: "k2" }).k1?.savedChanged, true, "another key's Move does not matter");
});

test("an answer leaves alone what was typed on a later offset meanwhile, and a drag replaces what was typed before", () => {
  const later = type({}, "k1", 6, "8");
  assert.equal(offsetsAfterMove(later, move, undefined, 2), later);
  assert.deepEqual(offsetsAfterMove({}, move, undefined, 2), {});
  const before = type({}, "k1", 3, "9");
  assert.deepEqual(offsetsAfterMove(before, move, before.k1, 2), {});
});

test("the label names the keys when there are several", () => {
  assert.equal(offsetsLabel(["k1"]), "a key offset (Move)");
  assert.equal(offsetsLabel(["k1", "k2"]), "the offsets of keys k1 and k2 (Move)");
  assert.equal(offsetsLabel(["k1", "k2", "k3"]), "the offsets of keys k1, k2 and k3 (Move)");
});

test("typed offsets whose key went away while the gap stayed are named unless typed back", () => {
  const typed = type(type(type({}, "k1", 3, "5"), "k2", 3, "3"), "k3", 4, "");
  assert.deepEqual(goneKeyOffsets(typed, saved({ k4: 6 })), [
    { id: "k1", text: "5" },
    { id: "k3", text: "" },
  ]);
  assert.deepEqual(goneKeyOffsets(typed, saved({ k1: 6, k2: 3, k3: 4 })), [], "moved, not gone");

  const asked = liveOffsets(type({}, "k1", 3, "5"), saved({ k1: 6 }), 2, null);
  const typedBackWhileAsked = type(asked, "k1", 6, "3");
  assert.deepEqual(goneKeyOffsets(typedBackWhileAsked, []), [{ id: "k1", text: "3" }], "edited while question was open");
});

test("what is typed during a Move that was saved but whose answer was lost stays, also the old offset", () => {
  const sent = type({}, "k1", 3, "5");
  for (const text of ["7", "3"]) {
    const on = type(sent, "k1", 3, text);
    const eventFirst = liveOffsets(offsetsAfterFailedMove(liveOffsets(on, saved({ k1: 5 }), 2, move), move), saved({ k1: 5 }), 2, null);
    const answerFirst = liveOffsets(liveOffsets(offsetsAfterFailedMove(on, move), saved({ k1: 3 }), 1, null), saved({ k1: 5 }), 2, null);
    for (const after of [eventFirst, answerFirst]) {
      assert.equal(after.k1?.text, text);
      assert.deepEqual(unappliedOffsets(after, null), ["k1"]);
    }
  }
  assert.deepEqual(liveOffsets(offsetsAfterFailedMove(sent, move), saved({ k1: 5 }), 2, null), {}, "the project holds what was typed");
  const refused = offsetsAfterFailedMove(type(sent, "k1", 3, "3"), move);
  assert.deepEqual(unappliedOffsets(refused, null), [], "refused: typed back is no edit");
  assert.deepEqual(liveOffsets(refused, saved({ k1: 6 }), 2, null), {}, "nor once something else moves the key");
  assert.deepEqual(offsetsAfterFailedMove({}, move), {});
});

test("typing through the new saved value keeps savedChanged and does not overwrite mid-typing", () => {
  // Point 1: typed 5, saved becomes 6, retyping 64 passes through 6 without dismissing savedChanged.
  const asked = liveOffsets(type({}, "k1", 3, "5"), saved({ k1: 6 }), 2, null);
  const atSix = liveOffsets(type(asked, "k1", 6, "6"), saved({ k1: 6 }), 2, null);
  assert.equal(atSix.k1?.savedChanged, true, "passing through 6 keeps savedChanged");
  const atSixtyFour = liveOffsets(type(atSix, "k1", 6, "64"), saved({ k1: 6 }), 2, null);
  assert.equal(atSixtyFour.k1?.savedChanged, true, "64 still waits for the user's choice");

  // Point 2: saved becomes 6 while 6 of 64 is in the field, then changes to 7 or user finishes 64.
  const typingSix = type({}, "k1", 3, "6");
  const savedSix = liveOffsets(typingSix, saved({ k1: 6 }), 2, null);
  assert.equal(savedSix.k1?.savedChanged, true);
  assert.equal(liveOffsets(savedSix, saved({ k1: 7 }), 3, null).k1?.text, "6", "6 is kept when saved changes to 7");
  assert.equal(liveOffsets(type(savedSix, "k1", 6, "64"), saved({ k1: 6 }), 2, null).k1?.savedChanged, true);
});

test("a lost Move with continued typing advances on without a conflict question", () => {
  const sent = type({}, "k1", 3, "5");
  const on = type(sent, "k1", 3, "7");
  const eventFirst = liveOffsets(offsetsAfterFailedMove(liveOffsets(on, saved({ k1: 5 }), 2, move), move), saved({ k1: 5 }), 2, null);
  const errorFirst = liveOffsets(liveOffsets(offsetsAfterFailedMove(on, move), saved({ k1: 3 }), 1, null), saved({ k1: 5 }), 2, null);
  for (const after of [eventFirst, errorFirst]) {
    assert.deepEqual(after, { k1: { text: "7", on: 5 } }, "user's own Move landed: no conflict question");
  }
});

test("a refused Move does not record sent, so retyping the previous value asks no question later", () => {
  const sent = type({}, "k1", 3, "5");
  const refused = offsetsAfterFailedMove(sent, move, true);
  const back = type(refused, "k1", 3, "3");
  assert.deepEqual(liveOffsets(back, saved({ k1: 5 }), 2, null), {}, "no question when another actor moves to 5");
});

test("a moving key stays in liveOffsets and is skipped by goneKeyOffsets until Move settles", () => {
  const sent = type({}, "k1", 3, "5");
  assert.deepEqual(liveOffsets(sent, saved({ k2: 4 }), 2, move), sent, "kept while Move is in flight");
  assert.deepEqual(goneKeyOffsets(sent, saved({ k2: 4 }), move), [], "not reported while Move is in flight");
});
