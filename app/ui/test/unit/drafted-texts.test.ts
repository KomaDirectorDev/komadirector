import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  type DismissedText, type FieldOffer, type FieldOffers, type OfferText, type PendingUse, PROMPT_FIELDS, type PromptField, afterNewDraft, afterTyping, afterUse, belowAfterUse, dismissLine, draftLines, endUse, keepReplaced, linesNow, offerRows, offersDraft,
  sortAnswered, sortDraft, startUse, undoDismiss, withDismissed, withNewestDraft, withOffers,
} from "../../src/workspaces/fill/draftedTexts.ts";
import { useUi } from "../../src/state/ui.ts";

const started = { text: "before", negative: "not before" };
const drafted = { text: "drafted", negative: "not drafted" };

describe("what a drafted prompt may replace", () => {
  test("replaces both texts when nothing was changed since the job started", () => {
    assert.deepEqual(sortDraft(drafted, started, { ...started }), { replace: drafted, offer: {} });
  });

  test("judges the prompt and the negative prompt apart", () => {
    assert.deepEqual(sortDraft(drafted, started, { ...started, text: "typed" }),
      { replace: { negative: "not drafted" }, offer: { text: "drafted" } });
    assert.deepEqual(sortDraft(drafted, started, { ...started, negative: "typed" }),
      { replace: { text: "drafted" }, offer: { negative: "not drafted" } });
    assert.deepEqual(sortDraft(drafted, started, { text: "typed", negative: "typed" }), { replace: {}, offer: drafted });
  });

  test("a text the user emptied was changed too", () => {
    assert.deepEqual(sortDraft(drafted, started, { ...started, text: "" }).offer, { text: "drafted" });
  });

  test("has nothing to offer for a text that was not drafted or is the drafted one already", () => {
    assert.deepEqual(sortDraft({ text: "drafted" }, started, { ...started, negative: "typed" }), { replace: { text: "drafted" }, offer: {} });
    assert.deepEqual(sortDraft(drafted, started, { ...started, text: "drafted" }).offer, {});
  });
});

describe("what the answer to a write may do", () => {
  const none = { typed: new Set<PromptField>(), seen: new Set<PromptField>() };
  const text = new Set<PromptField>(["text"]);

  test("shows the written texts in fields that were left alone", () => {
    assert.deepEqual(sortAnswered(drafted, started, started, none), { replace: drafted, offer: {}, typedOn: [] });
  });

  test("leaves a field alone that was typed in, also when it holds the same text again", () => {
    const left = { replace: { negative: "not drafted" }, offer: { text: "drafted" }, typedOn: [] };
    assert.deepEqual(sortAnswered(drafted, started, { ...started, text: "typed" }, { ...none, typed: text }), left);
    assert.deepEqual(sortAnswered(drafted, started, started, { ...none, typed: text }), left, "a letter typed and deleted");
  });

  test("offers no text again that the user typed on; one changed elsewhere is offered", () => {
    const now = { ...started, text: "drafted, on" };
    assert.deepEqual(sortAnswered({ text: "drafted" }, started, now, { typed: text, seen: text }), { replace: {}, offer: {}, typedOn: ["text"] });
    assert.deepEqual(sortAnswered({ text: "drafted" }, started, now, none), { replace: {}, offer: { text: "drafted" }, typedOn: [] });
  });

  test("a field that holds the written text needs no offer, also when it was typed in", () => {
    const now = { ...started, text: "drafted" };
    assert.deepEqual(sortAnswered({ text: "drafted" }, started, now, { typed: text, seen: text }), { replace: { text: "drafted" }, offer: {}, typedOn: [] });
  });
});

describe("what is offered beside a prompt field", () => {
  const meta = { style: "anime" };
  const mine = { value: "typed", by: null, meta: {} };
  const offers = draftLines(drafted, "prompt.test@1", meta);
  const draft = { value: "drafted", by: "prompt.test@1", meta };
  const { text: offer } = offers;
  assert.ok(offer);

  test("offers each drafted text that did not go in, and no empty one", () => {
    assert.deepEqual(offers.text, { text: draft, draft });
    assert.equal(offersDraft(offer), true);
    assert.deepEqual(draftLines({ text: "" }, "prompt.test@1", meta), {});
  });

  test("a draft that Put back replaces is another text, also when it is not the one that replaced the user's (#84)", () => {
    const second = { value: "drafted 2", by: "prompt.other@1", meta: {} };
    const line = afterUse({ text: mine, draft }, second);
    assert.deepEqual(line, { text: second, draft: second });
    assert.equal(offersDraft(line!), true);
    assert.deepEqual(afterNewDraft({ lines: [line!] }, undefined).lines, [], "the next draft ends it");
  });

  test("only Put back or Dismiss of its own line ends a line of the user's, not the same words from elsewhere (#84)", () => {
    const line = { text: mine, draft };
    const other = { text: { value: "other", by: null, meta: {} }, draft };
    const same = { value: "typed", by: "prompt.other@1", meta: {} };
    const write = Symbol("use");
    const after = (use: Pick<PendingUse, "used" | "replaced">, shown: string) => endUse(startUse({ lines: [other, line] }, { ...use, write }), write, true, shown).lines;
    assert.deepEqual(after({ used: other, replaced: same }, "other"), [line], "the same words were in the field");
    assert.deepEqual(after({ used: { text: same, draft: same }, replaced: { value: "x", by: null, meta: {} } }, "typed").filter(({ text }) => text.value === "typed"), [line], "a draft had the same words");
    assert.deepEqual(afterNewDraft({ lines: [line] }, { text: same, draft: same }).lines, [line], "a draft beside it has the same words");
    assert.deepEqual(afterTyping({ lines: [line] }, "typed", "typed over").lines, [line], "they were typed over");
  });

  test("a used draft offers the replaced text with its writer, and putting that back offers the draft again", () => {
    const replaced = afterUse(offer, mine);
    assert.deepEqual(replaced, { text: mine, draft });
    assert.equal(offersDraft(replaced!), false);
    assert.deepEqual(afterUse(replaced!, { value: "drafted", by: null, meta: {} }), offer);
  });

  test("a draft edited after it was used is what putting back offers: that text is the user's", () => {
    const edited = { ...mine, value: "drafted, edited" };
    assert.deepEqual(afterUse({ text: mine, draft }, edited), { text: edited, draft });
  });

  test("over an empty field a used draft leaves nothing, and a text put back offers the draft", () => {
    const empty = { ...mine, value: "" };
    assert.equal(afterUse(offer, empty), undefined);
    assert.deepEqual(afterUse({ text: mine, draft }, empty), offer);
  });
});

describe("a replaced text can be put back until it is written over or given up", () => {
  const text = (value: string, by: string | null = null) => ({ value, by, meta: {} });
  const D = text("drafted", "prompt.test@1");
  const M = text("typed");
  const draftLine: FieldOffer = { text: D, draft: D };
  const mineLine: FieldOffer = { text: M, draft: D };
  const write = Symbol("write");
  const use: PendingUse = { used: draftLine, replaced: M, write };
  const offered: FieldOffers = { lines: [draftLine] };
  const underWay = startUse(offered, use);
  /** The texts offered beside a field that holds `shown`. */
  const seen = (offers: FieldOffers, shown: string) => linesNow(offers, shown).map((line) => line.text.value).filter((value) => value !== shown);

  test("while the save is under way the field tells whether the draft went in", () => {
    assert.deepEqual(seen(underWay, "typed"), ["drafted"]);
    assert.deepEqual(seen(underWay, "drafted"), ["typed"], "also when the answer never comes");
    assert.deepEqual(seen(underWay, "changed by the assistant"), ["typed"]);
  });

  test("an answer ends only its own use; a refusal offers the draft again", () => {
    assert.deepEqual(endUse(underWay, write, true, "drafted"), { lines: [mineLine] });
    assert.deepEqual(endUse(underWay, write, false, "typed"), offered);
    assert.equal(endUse(underWay, Symbol("other"), true, "drafted"), underWay);
  });

  test("a draft edited before the answer leaves the replaced text, and putting it back offers the edited one", () => {
    const edited = afterTyping(underWay, "drafted", "drafted, edited");
    assert.deepEqual(edited, { lines: [mineLine] });
    assert.equal(endUse(edited, write, true, "drafted, edited"), edited);
    const back = endUse(startUse(edited, { used: mineLine, replaced: text("drafted, edited"), write }), write, true, "typed");
    assert.deepEqual(seen(back, "typed"), ["drafted, edited"]);
  });

  test("a replaced text typed on before the draft is in the field is written over", () => {
    assert.deepEqual(endUse(afterTyping(underWay, "typed", "typed on"), write, true, "typed on"), offered);
  });

  test("Dismiss on the draft while it is saved gives up the draft, not the replaced text", () => {
    const dismissed = dismissLine(underWay, "typed", draftLine);
    assert.deepEqual(seen(dismissed, "typed"), []);
    assert.deepEqual(endUse(dismissed, write, true, "drafted"), { lines: [mineLine] });
    assert.deepEqual(endUse(dismissed, write, false, "typed"), { lines: [] });
    assert.deepEqual(dismissLine(underWay, "drafted", mineLine), { lines: [] }, "on the replaced text it gives that up");
  });

  test("Dismiss removes only the exact line (kind and text) it was drawn for", () => {
    // Line already swapped to Put back: a stale Dismiss drawn for the draft removes nothing.
    assert.equal(dismissLine(underWay, "drafted", draftLine), underWay);
    // A Dismiss drawn for a replaced text does not remove a draft of the same text, and vice versa.
    const sameTextReplaced: FieldOffer = { text: D, draft: text("other", "prompt.test@1") };
    assert.equal(dismissLine(offered, "typed", sameTextReplaced), offered);
    const onlyReplaced: FieldOffers = { lines: [sameTextReplaced] };
    assert.equal(dismissLine(onlyReplaced, "typed", draftLine), onlyReplaced);
  });

  test("a new draft never takes a replaced text away, before or after the answer", () => {
    const fresh: FieldOffer = { text: text("second", "prompt.test@1"), draft: text("second", "prompt.test@1") };
    assert.deepEqual(afterNewDraft({ lines: [mineLine] }, fresh), { lines: [fresh, mineLine] });
    assert.deepEqual(afterNewDraft({ lines: [mineLine] }, undefined), { lines: [mineLine] });
    assert.deepEqual(afterNewDraft(offered, undefined), { lines: [] }, "a draft that was not used goes");
    const during = endUse(afterNewDraft(underWay, fresh), write, true, "drafted");
    assert.deepEqual(during, { lines: [mineLine, fresh] });
    // The second draft goes in over an edited first one: both texts of the user stay.
    const both = endUse(startUse(during, { used: fresh, replaced: text("edited"), write }), write, true, "second");
    assert.deepEqual(seen(both, "second"), ["typed", "edited"]);
  });

  test("after Use this text the replaced text can be brought back in every order of what comes next (point 8)", () => {
    type Step = "event" | "answer" | "dismiss draft" | "other draft goes in" | "other draft is offered" | "type";
    const orders = (steps: readonly Step[]): Step[][] =>
      [[], ...steps.flatMap((step) => orders(steps.filter((other) => other !== step)).map((rest) => [step, ...rest]))];
    const second = text("second", "prompt.test@1");
    let tried = 0;
    // An order without "answer" is one whose answer was lost; one that ends early is one that is late.
    for (const order of orders(["event", "answer", "dismiss draft", "other draft goes in", "other draft is offered", "type"])) {
      let offers = underWay;
      let shown = M.value;
      let typed = false;
      let writtenOver = false;
      for (const step of order) {
        if (step === "event" || step === "answer") {
          if (shown === M.value) shown = D.value;
          if (step === "answer") offers = endUse(offers, write, true, shown);
        } else if (step === "dismiss draft") offers = dismissLine(offers, shown, draftLine);
        else if (step === "other draft goes in") {
          if (!typed) shown = second.value;
          offers = afterNewDraft(offers, undefined);
        } else if (step === "other draft is offered") offers = afterNewDraft(offers, { text: second, draft: second });
        else {
          // Typing where the text still stands is the user writing over it.
          writtenOver ||= shown === M.value;
          offers = afterTyping(offers, shown, `${shown} on`);
          shown = `${shown} on`;
          typed = true;
        }
      }
      if (writtenOver) continue;
      tried += 1;
      assert.ok(shown === M.value || seen(offers, shown).includes(M.value), order.join(", "));
    }
    assert.ok(tried > 1000, `${tried} orders`);
  });

  test("a draft typed the same is not offered again; a replaced text typed the same is", () => {
    const same = afterTyping(offered, "typed", "drafted");
    assert.deepEqual(afterTyping(same, "drafted", "drafted, on"), { lines: [] });
    assert.deepEqual(afterTyping({ lines: [mineLine] }, "typ", "typed"), { lines: [mineLine] });
    assert.equal(afterTyping(offered, "typed", "typed"), offered);
  });

  test("a third text in the field is no proof that a text was put back", () => {
    // Put back of the user's text over the draft; whether it went in is not known.
    const back = startUse({ lines: [mineLine] }, { used: mineLine, replaced: D, write });
    assert.deepEqual(seen(back, "drafted"), ["typed"], "nothing was saved: it is still offered");
    // Point 13: a new draft ends the old draft's pending Put back, leaving no untrue line while keeping the user's text.
    const second = afterNewDraft(back, undefined);
    assert.deepEqual(seen(second, "second"), ["typed"], "another draft ends the old draft and keeps the user's text");
    assert.deepEqual(endUse(back, write, true, "by the assistant").lines, [draftLine, mineLine], "changed elsewhere before the answer");
    assert.deepEqual(seen(afterTyping(second, "second", "second, on"), "second, on"), ["typed"]);
    assert.deepEqual(endUse(back, write, true, "typed"), { lines: [draftLine] }, "once it is in the field the line goes");
    assert.deepEqual(seen(underWay, "second"), ["typed"], "a used draft is not offered again");
  });

  test("after a failed Put back over user-edited text, a new draft keeps both texts of the user (point 13)", () => {
    const edited = text("drafted, edited");
    const backEdited = startUse({ lines: [mineLine] }, { used: mineLine, replaced: edited, write });
    const second = afterNewDraft(backEdited, undefined);
    assert.deepEqual(seen(second, "second"), ["drafted, edited", "typed"]);
    // A failed Put back over a later plugin draft drops that plugin draft on a newer draft, keeping only user text.
    const backSecondDraft = startUse({ lines: [mineLine] }, { used: mineLine, replaced: text("second", "prompt.test@1"), write });
    assert.deepEqual(seen(afterNewDraft(backSecondDraft, undefined), "third"), ["typed"]);
    // A failed Put back over an empty field also ends on a new draft, leaving no old draft line.
    const backEmpty = startUse({ lines: [mineLine] }, { used: mineLine, replaced: text(""), write });
    assert.deepEqual(seen(afterNewDraft(backEmpty, undefined), "third"), ["typed"]);
    // Negative prompt: replaced has no writer (`by` is null), so matching `replaced.value === used.draft.value` drops it.
    const negDraft = text("not drafted", null);
    const negMine: FieldOffer = { text: text("not mine", null), draft: negDraft };
    const backNeg = startUse({ lines: [negMine] }, { used: negMine, replaced: negDraft, write });
    assert.deepEqual(seen(afterNewDraft(backNeg, undefined), "second negative"), ["not mine"]);
  });

  /** Dismisses `line` as the store does. */
  const dismiss = (offers: FieldOffers, all: readonly DismissedText[], shown: string, line: FieldOffer) =>
    ({ offers: dismissLine(offers, shown, line), all: withDismissed(all, "a->b", "text", offers, shown, line) });
  const three = ["first", "second", "third"].map((value): FieldOffer => ({ text: text(value), draft: D }));
  const [first, second, third] = three as [FieldOffer, FieldOffer, FieldOffer];

  test("a dismissed replaced text is brought back in its place, once (point 14)", () => {
    const before: FieldOffers = { lines: three };
    const { offers: after, all } = dismiss(before, [], "drafted", second);
    const [dismissed] = all;
    assert.ok(dismissed);
    assert.deepEqual(after, { lines: [first, third] });
    assert.deepEqual(undoDismiss(after, "drafted", dismissed), before);
    // Lines that came or went meanwhile do not move it.
    const fresh: FieldOffer = { text: text("fresh", "prompt.test@1"), draft: text("fresh", "prompt.test@1") };
    assert.deepEqual(undoDismiss(afterNewDraft(after, fresh), "drafted", dismissed).lines, [fresh, first, second, third]);
    assert.deepEqual(undoDismiss({ lines: [third] }, "drafted", dismissed).lines, [second, third]);
    assert.deepEqual(undoDismiss({ lines: [] }, "drafted", dismissed).lines, [second]);
    // Offered already, or in the field: no second line.
    assert.equal(undoDismiss(before, "drafted", dismissed), before);
    assert.deepEqual(offerRows(three, all), three.map((line) => ({ line })));
    assert.equal(undoDismiss(after, "second", dismissed), after);
    // A draft of the same text gives its line to the user's text.
    const same: FieldOffer = { text: text("second", "prompt.test@1"), draft: text("second", "prompt.test@1") };
    assert.deepEqual(undoDismiss({ lines: [same, third] }, "drafted", dismissed).lines, [second, third]);
    assert.equal(withDismissed(all, "a->b", "text", offered, "typed", draftLine), all, "its job keeps a draft");
  });

  test("no line moves in any order of Dismiss and Undo of several lines, with a Put back at any step", () => {
    const orders = (places: readonly number[]): number[][] =>
      places.length === 0 ? [[]] : places.flatMap((place) => orders(places.filter((other) => other !== place)).map((rest) => [place, ...rest]));
    const all = orders([0, 1, 2]);
    let putBacks = 0;
    for (const gone of all) for (const back of all) for (let step = 0; step <= 6; step += 1) for (const place of [0, 1, 2]) for (const accepted of [true, false]) {
      /** What each place holds, dismissed or not. */
      const places = [...three];
      let shown = "now";
      let now: ReturnType<typeof dismiss> = { offers: { lines: three }, all: [] };
      const inPlace = () => assert.deepEqual(offerRows(linesNow(now.offers, shown), now.all).map(({ line }) => line), places,
        `Dismiss ${gone.join()}, Undo ${back.join()}, Put back of ${place} at ${step}, ${accepted ? "accepted" : "refused"}`);
      const putBack = () => {
        const used = places[place]!;
        if (!now.offers.lines.includes(used)) return;
        putBacks += 1;
        const pressed: PendingUse = { used, replaced: text(shown), write };
        now = { offers: startUse(now.offers, pressed), all: belowAfterUse(now.all, "a->b", "text", pressed) };
        inPlace();
        if (accepted) {
          places[place] = { text: pressed.replaced, draft: D };
          shown = used.text.value;
          inPlace(); // the text is in the field, the answer is not there yet
        }
        now = { ...now, offers: endUse(now.offers, write, accepted, shown) };
        inPlace();
      };
      for (let at = 0; at <= 6; at += 1) {
        if (at === step) putBack();
        if (at < 3) now = dismiss(now.offers, now.all, shown, places[gone[at]!]!);
        else if (at < 6) {
          const undo = now.all.find((one) => one.line === places[back[at - 3]!]);
          assert.ok(undo);
          now = { offers: undoDismiss(now.offers, shown, undo), all: now.all.filter((one) => one !== undo) };
        }
        inPlace();
      }
      assert.deepEqual(now, { offers: { lines: places }, all: [] });
    }
    assert.ok(putBacks > 0);
  });

  test("a use moves only below the dismissed texts of its own field; over an empty field the draft is offered there", () => {
    const { all } = dismiss({ lines: three }, [], "now", first);
    const pressed: PendingUse = { used: third, replaced: text("now"), write };
    assert.deepEqual(belowAfterUse(all, "a->b", "negative", pressed), all);
    assert.deepEqual(belowAfterUse(all, "b->c", "text", pressed), all);
    assert.deepEqual(belowAfterUse(all, "a->b", "text", pressed)[0]?.below, ["second", "third", "now"]);
    assert.deepEqual(belowAfterUse(all, "a->b", "text", { ...pressed, replaced: text("") })[0]?.below, ["second", "third", "drafted"]);
  });

  test("of two dismissed texts that do not know each other the newest is above", () => {
    const entry = (line: FieldOffer): DismissedText => ({ gap: "a->b", field: "text", line, below: [] });
    assert.deepEqual(offerRows([third], [entry(first), entry(second)]).map(({ line }) => line), [third, first, second]);
  });

  test("a text dismissed, offered again and dismissed again has one Undo", () => {
    const once = dismiss({ lines: three }, [], "now", second);
    const twice = dismiss({ lines: three }, once.all, "now", second);
    assert.equal(twice.all.length, 1);
    assert.deepEqual(offerRows(twice.offers.lines, twice.all).map(({ line }) => line), three);
  });

  test("Undo while another use is under way keeps that use", () => {
    const other: FieldOffer = { text: text("other"), draft: D };
    const during = startUse({ lines: [draftLine, other] }, use);
    const { offers: after, all: [dismissed] } = dismiss(during, [], "typed", other);
    assert.ok(dismissed);
    const back = undoDismiss(after, "typed", dismissed);
    assert.deepEqual(back, during);
    assert.deepEqual(seen(endUse(back, write, true, "drafted"), "drafted"), ["typed", "other"]);
  });

  test("the store keeps each dismissed replaced text while its gap is shown (point 14)", () => {
    const ui = useUi.getState;
    const show = (gap: [string, string] | null) => ui().setShownGap(gap && { opening: "one", choice: null, gap });
    const linesOf = (field: PromptField) => ui().offeredDrafts.get("a->b")?.[field]?.lines ?? [];
    const texts = () => ui().dismissedOffers.map(({ line }) => line.text.value);
    const undo = (value: string) => {
      const dismissed = ui().dismissedOffers.find(({ line }) => line.text.value === value);
      assert.ok(dismissed);
      ui().undoDismissOffer(dismissed, "now");
      return dismissed;
    };
    const otherLine: FieldOffer = { text: text("other"), draft: D };
    const begin = () => {
      ui().resetProjectState();
      show(["a", "b"]);
      ui().changeOffers("a->b", "text", () => ({ lines: [draftLine, mineLine, second] }));
      ui().changeOffers("a->b", "negative", () => ({ lines: [otherLine] }));
      ui().dismissOffer("a->b", "text", "now", mineLine);
      ui().dismissOffer("a->b", "negative", "now", otherLine);
      ui().dismissOffer("a->b", "text", "now", second);
      assert.deepEqual(texts(), ["second", "other", "typed"], "newest first, of both fields");
    };
    begin();
    assert.deepEqual([linesOf("text"), linesOf("negative")], [[draftLine], []]);
    // A draft dismissed, a line that is gone already and the same gap shown again do not end them.
    ui().dismissOffer("a->b", "text", "now", draftLine);
    ui().dismissOffer("a->b", "text", "now", mineLine);
    show(["a", "b"]);
    const mine = undo("typed");
    assert.deepEqual([linesOf("text"), texts()], [[mineLine], ["second", "other"]], "only that one");
    ui().undoDismissOffer(mine, "now");
    assert.deepEqual(linesOf("text"), [mineLine], "a second Undo does nothing");
    undo("other");
    undo("second");
    assert.deepEqual([linesOf("text"), linesOf("negative"), texts()], [[mineLine, second], [otherLine], []]);

    begin();
    show(["b", "c"]);
    assert.deepEqual(texts(), [], "another gap");
    begin();
    show(null);
    assert.deepEqual(texts(), [], "Fill was left");
    begin();
    ui().resetProjectState();
    assert.deepEqual(texts(), [], "another project");
    show(null);
  });

  test("over an empty field a used draft leaves no line", () => {
    const empty = startUse(offered, { used: draftLine, replaced: text(""), write });
    assert.deepEqual(seen(empty, ""), ["drafted"]);
    assert.deepEqual(seen(empty, "drafted"), []);
    assert.deepEqual(endUse(empty, write, true, "drafted"), { lines: [] });
  });

  test("offers are kept per gap and field, and a gap with none is left out", () => {
    const one = withOffers(new Map(), "a->b", "text", () => offered);
    const two = withOffers(one, "a->b", "negative", () => offered);
    assert.deepEqual([...two], [["a->b", { text: offered, negative: offered }]]);
    assert.equal(withOffers(two, "b->c", "text", (offers) => offers), two);
    const left = withOffers(two, "a->b", "text", () => ({ lines: [] }));
    assert.deepEqual([...left], [["a->b", { negative: offered }]]);
    assert.equal(withOffers(left, "a->b", "negative", () => ({ lines: [] })).size, 0);
    assert.equal(two.size, 1, "the map given is not changed");
  });

  test("a draft that replaces a field on its own offers Put back for user, changed or unknown text, not for an unchanged draft or empty field", () => {
    const draftFor = (field: PromptField, value: string): OfferText => ({ value, by: "prompt.template@1", meta: field === "text" ? { style: "anime" } : {} });
    const runReplace = (field: PromptField, replaced: OfferText, next: string, existing: FieldOffers = { lines: [] }) => {
      if (!keepReplaced(replaced, next)) return afterNewDraft(existing, undefined);
      const draft = draftFor(field, next);
      const write = Symbol(field);
      const started = startUse(existing, { used: { text: draft, draft }, replaced, write });
      return afterNewDraft(endUse(started, write, true, next), undefined);
    };

    for (const field of PROMPT_FIELDS) {
      const next = field === "text" ? "new draft prompt" : "new draft negative";
      // User's text: offered with Put back, same way as after Use this text.
      const userText: OfferText = { value: `my ${field}`, by: null, meta: {} };
      assert.equal(keepReplaced(userText, next), true, `${field}: user text`);
      const afterUser = runReplace(field, userText, next);
      assert.equal(afterUser.lines.length, 1, `${field}: one Put back line`);
      assert.equal(offersDraft(afterUser.lines[0]!), false);
      assert.equal(afterUser.lines[0]!.text.value, userText.value);

      // Unchanged earlier draft: nothing offered.
      const earlierDraft: OfferText = { value: `earlier ${field} draft`, by: "prompt.other@1", meta: {} };
      assert.equal(keepReplaced(earlierDraft, next), false, `${field}: unchanged earlier draft`);
      assert.deepEqual(runReplace(field, earlierDraft, next), { lines: [] });

      // Changed earlier draft (user edited it, so writer is null): offered with Put back.
      const changedDraft: OfferText = { value: `earlier ${field} draft, edited`, by: null, meta: {} };
      assert.equal(keepReplaced(changedDraft, next), true, `${field}: changed draft`);
      assert.equal(runReplace(field, changedDraft, next).lines[0]?.text.value, changedDraft.value);

      // Empty field: nothing offered.
      assert.equal(keepReplaced({ value: "", by: null, meta: {} }, next), false, `${field}: empty`);
      assert.deepEqual(runReplace(field, { value: "", by: null, meta: {} }, next), { lines: [] });

      // Unknown writer (null or empty string, e.g. negative prompt loaded from project.json): keep the text.
      assert.equal(keepReplaced({ value: `unknown ${field}`, by: null, meta: {} }, next), true, `${field}: unknown (null)`);
      assert.equal(keepReplaced({ value: `unknown ${field}`, by: "", meta: {} }, next), true, `${field}: unknown (empty by)`);
      assert.equal(runReplace(field, { value: `unknown ${field}`, by: "", meta: {} }, next).lines[0]?.text.value, `unknown ${field}`);

      // Imported in-between plan prompt (no job of the app keeps it): offered with Put back, preserving `by`.
      const imported: OfferText = { value: `imported ${field}`, by: "inbetween_plan:vlm", meta: {} };
      assert.equal(keepReplaced(imported, next), true, `${field}: imported inbetween_plan`);
      const afterImported = runReplace(field, imported, next);
      assert.equal(afterImported.lines[0]?.text.value, imported.value);
      assert.equal(afterImported.lines[0]?.text.by, "inbetween_plan:vlm");

      // Same text as the new draft: nothing replaced, nothing offered.
      assert.equal(keepReplaced({ value: next, by: null, meta: {} }, next), false, `${field}: same text`);
      assert.deepEqual(runReplace(field, { value: next, by: null, meta: {} }, next), { lines: [] });
    }
  });

  test("a draft replacing user text uses startUse/endUse/Dismiss/Undo and handles refusal, lost answer and typing", () => {
    const ui = useUi.getState;
    ui().resetProjectState();

    // Full flow via startOfferUse + dismissOffer + undoDismissOffer.
    ui().setShownGap({ opening: "one", choice: null, gap: ["a", "b"] });
    const draft: OfferText = { value: "new draft", by: "prompt.template@1", meta: {} };
    const mine: OfferText = { value: "my prompt", by: null, meta: {} };
    const write = Symbol("draft");
    ui().startOfferUse("a->b", "text", { used: { text: draft, draft }, replaced: mine, write });
    // Before the draft reaches the field, nothing is shown; once it does (also on a lost answer), Put back is shown.
    assert.deepEqual(seen(ui().offeredDrafts.get("a->b")!.text!, "my prompt"), []);
    assert.deepEqual(seen(ui().offeredDrafts.get("a->b")!.text!, "new draft"), ["my prompt"]);
    // A 4xx refusal drops the pending use and offers nothing.
    assert.deepEqual(endUse(ui().offeredDrafts.get("a->b")!.text!, write, false, "my prompt"), { lines: [] });
    // On success, endUse + afterNewDraft leaves Put back, and Dismiss + Undo restores it.
    ui().changeOffers("a->b", "text", (now) => afterNewDraft(endUse(now, write, true, "new draft"), undefined));
    const line = ui().offeredDrafts.get("a->b")!.text!.lines[0]!;
    assert.equal(line.text.value, "my prompt");
    ui().dismissOffer("a->b", "text", "new draft", line);
    assert.equal(ui().offeredDrafts.get("a->b")?.text, undefined);
    assert.equal(ui().dismissedOffers.length, 1);
    ui().undoDismissOffer(ui().dismissedOffers[0]!, "new draft");
    assert.equal(ui().offeredDrafts.get("a->b")?.text?.lines[0]?.text.value, "my prompt");
    ui().setShownGap(null);
  });

  test("a refused write still keeps the replaced text when something else changed the field meanwhile (point 22)", () => {
    const assistant = text("by the assistant", "prompt.template@1");
    // Fill's own draft replaces user text; assistant writes before Fill's save is refused.
    const pending = startUse({ lines: [] }, { used: draftLine, replaced: M, write });
    const withOutside = withNewestDraft(afterNewDraft(pending, undefined), assistant);
    const settled = endUse(withOutside, write, false, assistant.value);
    assert.deepEqual(seen(settled, assistant.value), [M.value]);
    assert.equal(settled.lines.length, 1);
    assert.equal(offersDraft(settled.lines[0]!), false);
    // Putting the user's text back offers the assistant's text as another text (Use this text), not as the user's.
    const back = endUse(startUse(settled, { used: settled.lines[0]!, replaced: assistant, write }), write, true, M.value);
    assert.equal(back.lines.length, 1);
    assert.equal(offersDraft(back.lines[0]!), true);
    assert.equal(back.lines[0]!.text.value, assistant.value);

    // If the assistant emptied the field instead, Put back leaves no blank line.
    const emptyOutside = text("", null);
    const emptied = endUse(withNewestDraft(afterNewDraft(pending, undefined), emptyOutside), write, false, "");
    assert.deepEqual(seen(emptied, ""), [M.value]);
    assert.deepEqual(endUse(startUse(emptied, { used: emptied.lines[0]!, replaced: emptyOutside, write }), write, true, M.value), { lines: [] });

    // If the assistant wrote the user's own text, withNewestDraft does not turn it into a draft.
    assert.equal(withNewestDraft(pending, M), pending);

    // B1: when the refusal arrives before FillWorkspace redraws `shown`, `shown` still equals `replaced.value`,
    // while `outside` was already noted on the pending use: `endUse` must still keep the replaced text.
    const staleShown = endUse(withOutside, write, false, M.value);
    assert.deepEqual(seen(staleShown, assistant.value), [M.value]);
    assert.equal(staleShown.lines.length, 1);
    assert.equal(offersDraft(staleShown.lines[0]!), false);
    const backFromStale = endUse(startUse(staleShown, { used: staleShown.lines[0]!, replaced: assistant, write }), write, true, M.value);
    assert.equal(backFromStale.lines.length, 1);
    assert.equal(offersDraft(backFromStale.lines[0]!), true);
    assert.equal(backFromStale.lines[0]!.text.value, assistant.value);
  });
});
