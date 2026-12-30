// A text that something else than this page saves (point 21), as the assistant's draft_gap_prompt and set_gap_prompt
// do: the page sees only the project change. Which changes offer the replaced text with Put back, and which do not.
import { QueryClient } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { beforeEach, describe, test } from "node:test";
import { type CoreKey, keys } from "../../src/core/coreLaunch.ts";
import type { ProjectView } from "../../src/core/projectRead.ts";
import { useUi } from "../../src/state/ui.ts";
import { noteOwnWrite, showTypedFields, watchOutsideTexts } from "../../src/workspaces/fill/outsideTexts.ts";
import { type OfferText, PROMPT_FIELDS, type PromptField, endUse, linesNow, offersDraft } from "../../src/workspaces/fill/draftedTexts.ts";

const BY = "prompt.test@1";
const GAP = "a->b";
const MINE = { text: "mine", negative: "not mine", by: null };
const DRAFT = { text: "drafted", negative: "not drafted", by: BY };
interface Prompt { text: string; negative: string; by: string | null }

const record = (key: string, prompt: Prompt, children: unknown[] = []) => {
  const [after, before] = key.split("->");
  return { after, before, prompt, children };
};
const view = (gaps: unknown[], opening = "one") => ({ opening, project: { gaps, cuts: ["a", "b", "c"].map((id) => ({ id })) } }) as unknown as ProjectView;

/** The page's project cache with Fill's store: `show` is a version of the project that arrives. */
function page(t: { after: (fn: () => void) => void }, first: ProjectView | null = view([record(GAP, MINE)])) {
  const queries = new QueryClient();
  const core = "launch-test" as CoreKey;
  const show = (now: ProjectView | null) => void queries.setQueryData(keys.project(core), now);
  if (first) show(first);
  t.after(watchOutsideTexts(queries, core));
  t.after(() => queries.clear());
  return { show, prompt: (now: Prompt) => show(view([record(GAP, now)])) };
}

/** What is offered beside the field while it holds `shown`: `+` a draft, `-` a replaced text. */
const offered = (field: PromptField, shown: string, gap = GAP): string[] => {
  const offers = useUi.getState().offeredDrafts.get(gap)?.[field];
  return offers ? linesNow(offers, shown).filter(({ text }) => text.value !== shown).map((line) => `${offersDraft(line) ? "+" : "-"}${line.text.value}`) : [];
};
const nothing = () => assert.equal(useUi.getState().offeredDrafts.size, 0);

describe("a text saved from outside the page (point 21)", () => {
  beforeEach(() => useUi.getState().resetProjectState());

  test("offers both texts of the user, also when Fill is not on screen", (t) => {
    page(t).prompt(DRAFT);
    for (const field of PROMPT_FIELDS) assert.deepEqual(offered(field, DRAFT[field]), [`-${MINE[field]}`]);
    assert.deepEqual(useUi.getState().draftedNegative.get(GAP), { value: "not drafted", by: BY }, "Fill's next draft knows it for a draft");
  });

  test("judges the two fields apart, and a draft without a negative prompt leaves that one alone", (t) => {
    page(t).prompt({ ...DRAFT, negative: MINE.negative });
    assert.deepEqual(offered("text", "drafted"), ["-mine"]);
    assert.deepEqual(offered("negative", MINE.negative), []);
  });

  test("offers nothing over an empty field, the same text or an unchanged earlier draft", (t) => {
    const { prompt } = page(t, view([]));
    prompt(DRAFT);
    nothing();
    prompt({ text: "drafted 2", negative: "not drafted 2", by: BY });
    nothing();
    prompt({ text: "drafted 2", negative: "not drafted 2", by: "prompt.other@1" });
    nothing();
  });

  test("offers an imported prompt, and a negative prompt whose writer is not known", (t) => {
    page(t, view([record(GAP, { ...MINE, by: "inbetween_plan:vlm" })])).prompt(DRAFT);
    assert.deepEqual(offered("text", "drafted"), ["-mine"]);
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"]);
    assert.equal(useUi.getState().offeredDrafts.get(GAP)?.text?.lines[0]?.text.by, "inbetween_plan:vlm");
  });

  test("offers the user's negative prompt when the draft changes that one alone, and does not take the new one for a sure draft", (t) => {
    const { prompt } = page(t, view([record(GAP, { ...DRAFT, negative: "not mine" })]));
    prompt(DRAFT);
    assert.deepEqual(offered("text", "drafted"), []);
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"]);
    assert.equal(useUi.getState().draftedNegative.get(GAP), undefined);
  });

  test("offers the user's texts when the assistant writes a prompt itself or another client saves one", (t) => {
    page(t).prompt({ text: "written", negative: "not written", by: null });
    assert.deepEqual(offered("text", "written"), ["-mine"]);
    assert.deepEqual(offered("negative", "not written"), ["-not mine"]);
    assert.equal(useUi.getState().draftedNegative.get(GAP), undefined);
  });

  test("over an empty field or an unchanged earlier draft a written text offers nothing", (t) => {
    const { prompt } = page(t, view([record(GAP, { ...DRAFT, negative: "" })]));
    prompt({ text: "written", negative: "not written", by: null });
    nothing();
  });

  test("offers a text that was emptied from outside, and leaves no blank line once it is put back", (t) => {
    const { prompt } = page(t);
    prompt({ text: "", negative: "", by: null });
    const ui = useUi.getState();
    for (const field of PROMPT_FIELDS) {
      assert.deepEqual(offered(field, ""), [`-${MINE[field]}`]);
      const used = useUi.getState().offeredDrafts.get(GAP)?.[field]?.lines[0];
      assert.ok(used);
      const write = Symbol(field);
      ui.startOfferUse(GAP, field, { used, replaced: { value: "", by: null, meta: {} }, write });
      ui.changeOffers(GAP, field, (offers) => endUse(offers, write, true, MINE[field]));
    }
    nothing();
  });

  test("texts written one after the other pile up nothing: only the user's are offered, each once", (t) => {
    const { prompt } = page(t);
    for (const n of [1, 2, 3]) prompt({ text: `written ${n}`, negative: `not written ${n}`, by: null });
    prompt(DRAFT);
    assert.deepEqual(offered("text", "drafted"), ["-mine"]);
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"]);
    // What the user makes of it is the user's again, also when it ends as the text from outside.
    for (const text of ["edited", "drafted"]) {
      const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text }, by: null });
      prompt({ ...DRAFT, text, by: null });
      over();
    }
    prompt({ ...DRAFT, text: "written 4", by: null });
    assert.deepEqual(offered("text", "written 4"), ["-drafted", "-mine"]);
  });

  /** Presses Put back on the line of `value` while the prompt holds `shown`. */
  const putBack = (prompt: (now: Prompt) => void, value: string, shown: string) => {
    const used = useUi.getState().offeredDrafts.get(GAP)?.text?.lines.find(({ text }) => text.value === value);
    assert.ok(used);
    const write = Symbol("put back");
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: value }, by: null });
    useUi.getState().startOfferUse(GAP, "text", { used, replaced: { value: shown, by: null, meta: {} }, write });
    prompt({ ...MINE, text: value });
    over();
    useUi.getState().changeOffers(GAP, "text", (offers) => endUse(offers, write, true, value));
  };

  test("the line of the user's text knows the newest text from outside, so rounds of two writes and Put back leave one line", (t) => {
    const { prompt } = page(t);
    for (let round = 1; round <= 4; round++) {
      prompt({ ...MINE, text: `w1 ${round}` });
      prompt({ ...MINE, text: `w2 ${round}` });
      const lines = useUi.getState().offeredDrafts.get(GAP)?.text?.lines.map(({ text, draft }) => [text.value, draft.value]);
      assert.deepEqual(lines, [["mine", `w2 ${round}`]]);
      putBack(prompt, "mine", `w2 ${round}`);
      assert.deepEqual(offered("text", "mine"), [`+w2 ${round}`]);
    }
    prompt({ ...MINE, text: "" });
    putBack(prompt, "mine", "");
    assert.deepEqual(offered("text", "mine"), []);
  });

  test("an older text of the user's knows it too, after an edit or typing in between", (t) => {
    const { prompt } = page(t);
    prompt({ ...MINE, text: "w1" });
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "edited" }, by: null });
    prompt({ ...MINE, text: "edited" });
    over();
    prompt({ ...MINE, text: "w2" });
    putBack(prompt, "mine", "w2");
    assert.deepEqual(offered("text", "mine"), ["-edited", "+w2"]);

    const end = showTypedFields("one", () => "typing");
    prompt({ ...MINE, text: "w3" });
    end();
    putBack(prompt, "edited", "w3");
    assert.deepEqual(offered("text", "edited").filter((line) => line.endsWith("w3")), ["+w3"]);
  });

  test("a text of the user's that comes back from outside stays the user's after Put back of another one", (t) => {
    const { prompt } = page(t);
    prompt({ ...MINE, text: "w1" });
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "second" }, by: null });
    prompt({ ...MINE, text: "second" });
    over();
    prompt({ ...MINE, text: "w2" });
    assert.deepEqual(offered("text", "w2"), ["-second", "-mine"]);
    prompt(MINE);
    putBack(prompt, "second", "mine");
    assert.deepEqual(offered("text", "second"), ["-mine"]);
    prompt({ ...MINE, text: "w3" });
    assert.deepEqual(offered("text", "w3"), ["-second", "-mine"], "the next text from outside ends neither");
  });

  test("a text from outside that came before the answer to the user's save is not taken for a replaced one later", (t) => {
    const { prompt } = page(t);
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "newer" }, by: null });
    prompt({ ...MINE, text: "w1" });
    over(); // It was saved before w1, so the field shows w1 now.
    prompt({ ...MINE, text: "w2" });
    putBack(prompt, "newer", "w2");
    assert.deepEqual(offered("text", "newer"), ["+w2"]);
    prompt({ ...MINE, text: "w3" });
    assert.deepEqual(offered("text", "w3"), ["-newer"]);
  });

  test("a text that may be the user's own is offered as a replaced one after Put back of an older one", (t) => {
    const { prompt } = page(t);
    prompt({ ...MINE, text: "w1" });
    noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "newer" }, by: null })(true); // Its answer was lost.
    prompt({ ...MINE, text: "newer" });
    putBack(prompt, "mine", "newer");
    assert.deepEqual(offered("text", "mine"), ["-newer"]);
    prompt({ ...MINE, text: "w2" });
    assert.deepEqual(offered("text", "w2"), ["-mine", "-newer"]);
  });

  test("a text of the user's whose answer was lost, or that was typed the same, is not taken for one from outside", (t) => {
    const { prompt } = page(t);
    noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "newer" }, by: null })(true);
    prompt({ ...MINE, text: "newer" });
    prompt({ ...MINE, text: "written" });
    assert.deepEqual(offered("text", "written"), ["-newer", "-mine"]);
    const end = showTypedFields("one", (_gap, field) => (field === "negative" ? "not typed" : undefined));
    prompt({ text: "written", negative: "not typed", by: null });
    end();
    assert.deepEqual(offered("negative", "not typed"), []);
    prompt({ text: "written", negative: "not written", by: null });
    assert.deepEqual(offered("negative", "not written"), ["-not typed"]);
    // A lost write of a project before plays no part any more.
    noteOwnWrite({ opening: "two", gap: GAP, texts: { text: "x" }, by: null })();
  });

  test("a Put back whose answer is lost before the project update keeps its draft and stays Put back", (t) => {
    const { prompt } = page(t);
    const ui = useUi.getState();
    const draft: OfferText = { value: "drafted", by: BY, meta: {} };
    const edited: OfferText = { value: "drafted and more", by: null, meta: {} };
    const mine: OfferText = { value: MINE.text, by: null, meta: {} };
    // User edited the draft, then put back MINE: `edited` is offered with Put back (draft is still `drafted`).
    ui.changeOffers(GAP, "text", () => ({ lines: [{ text: edited, draft }] }));
    // User clicks Put back on `edited`, and the PUT answer is lost before the project update arrives.
    const used = useUi.getState().offeredDrafts.get(GAP)?.text?.lines[0];
    assert.ok(used);
    const write = Symbol("put back edited");
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: edited.value }, by: null });
    ui.startOfferUse(GAP, "text", { used, replaced: mine, write });
    over(true);
    // Project update arrives with `edited`, then user clicks Put back on `mine`: `edited` stays Put back, not Use this text.
    prompt({ ...MINE, text: edited.value });
    assert.deepEqual(offered("text", edited.value), ["-mine"]);
    const mineLine = linesNow(useUi.getState().offeredDrafts.get(GAP)!.text!, edited.value)[0];
    assert.ok(mineLine);
    const write2 = Symbol("put back mine");
    const over2 = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: MINE.text }, by: null });
    ui.startOfferUse(GAP, "text", { used: mineLine, replaced: edited, write: write2 });
    prompt(MINE);
    over2();
    ui.changeOffers(GAP, "text", (offers) => endUse(offers, write2, true, MINE.text));
    assert.deepEqual(offered("text", MINE.text), [`-${edited.value}`]);
  });

  test("an automatic draft whose answer is lost retires an earlier offered draft on refresh", (t) => {
    const { prompt } = page(t);
    const ui = useUi.getState();
    const old: OfferText = { value: "outdated", by: BY, meta: {} };
    const newer: OfferText = { value: "fresh", by: BY, meta: { style: "new style" } };
    ui.changeOffers(GAP, "text", () => ({ lines: [{ text: old, draft: old }] }));
    ui.startOfferUse(GAP, "text", {
      used: { text: newer, draft: newer },
      replaced: { value: MINE.text, by: null, meta: {} },
      write: Symbol("draft"),
      automatic: true,
    });
    noteOwnWrite({ opening: "one", gap: GAP, texts: { text: newer.value }, by: BY })(true);
    prompt({ ...MINE, text: newer.value, by: BY });
    assert.deepEqual(offered("text", newer.value), [`-${MINE.text}`]);
    assert.deepEqual(useUi.getState().draftMetadata.get(GAP), { style: "new style" });
  });

  test("a Put back whose answer is lost applies the restored text's metadata on refresh", (t) => {
    const { prompt } = page(t, view([record(GAP, DRAFT)]));
    const ui = useUi.getState();
    const replaced: OfferText = { value: DRAFT.text, by: BY, meta: { style: "old style" } };
    const used = { text: { value: MINE.text, by: null, meta: {} }, draft: replaced };
    ui.setDraftMeta(GAP, replaced.meta);
    ui.changeOffers(GAP, "text", () => ({ lines: [used] }));
    ui.startOfferUse(GAP, "text", { used, replaced, write: Symbol("put back") });
    noteOwnWrite({ opening: "one", gap: GAP, texts: { text: MINE.text }, by: null })(true);
    prompt({ ...DRAFT, text: MINE.text, by: null });
    assert.deepEqual(useUi.getState().draftMetadata.get(GAP), {});
    assert.deepEqual(offered("text", MINE.text), [`+${DRAFT.text}`]);
  });

  test("a plugin draft reusing the text of a lost user write stays offered as a draft, not Put back", (t) => {
    const { prompt } = page(t);
    noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "same" }, by: null })(true);
    prompt({ ...MINE, text: "same" });
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "later" }, by: null });
    prompt({ ...MINE, text: "later" });
    over();
    prompt({ ...MINE, text: "same", by: BY });
    putBack(prompt, "later", "same");
    assert.deepEqual(offered("text", "later"), ["+same", "-mine"]);
  });

  test("the prompt of an imported gap is no change from outside: what replaces it offers it", (t) => {
    const { show } = page(t);
    const imported = { text: "imported", negative: "", by: null };
    show(view([record(GAP, MINE), record("d->e", imported)]));
    nothing();
    show(view([record(GAP, MINE), record("d->e", { ...imported, text: "written" })]));
    assert.deepEqual(offered("text", "written", "d->e"), ["-imported"]);
  });

  test("the page's own draft, Undo or Put back is not taken for one, whether its answer or the event comes first", (t) => {
    const { prompt } = page(t);
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "drafted", negative: "not drafted" }, by: BY });
    prompt(DRAFT);
    over();
    nothing();
    // The user's own negative prompt, saved under the `by` of an earlier draft.
    const saved = noteOwnWrite({ opening: "one", gap: GAP, texts: { negative: "typed" }, by: null });
    prompt({ ...DRAFT, negative: "typed" });
    nothing();
    // The next change is not the page's any more, although the answer is not there yet.
    prompt({ ...DRAFT, negative: "not drafted 2" });
    saved();
    assert.deepEqual(offered("negative", "not drafted 2"), ["-typed"]);
  });

  test("a write to another gap or in another opening does not hide a draft, nor does one under another name", (t) => {
    const { prompt } = page(t);
    const texts = { text: "drafted", negative: "not drafted" };
    const over = [
      noteOwnWrite({ opening: "one", gap: "b->c", texts, by: BY }),
      noteOwnWrite({ opening: "two", gap: GAP, texts, by: BY }),
      noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "drafted" }, by: null }),
    ];
    prompt(DRAFT);
    for (const end of over) end();
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"]);
  });

  test("a save of the user's that the draft overtook is what is offered", (t) => {
    const { prompt } = page(t);
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "newer" }, by: null });
    prompt(DRAFT);
    over();
    assert.deepEqual(offered("text", "drafted"), ["-newer"], "it was saved before the draft");
    assert.deepEqual(offered("text", "newer"), ["+drafted"], "it was saved after the draft");
  });

  test("a negative prompt replaced right before the user's own prompt went in is offered, though nobody is named", (t) => {
    const { prompt } = page(t);
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: "newer" }, by: null });
    prompt({ text: "newer", negative: "not drafted", by: null });
    over();
    assert.deepEqual(offered("text", "newer"), []);
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"]);
  });

  test("text being typed stays, with the draft beside it, and no text is offered twice", (t) => {
    const { prompt } = page(t);
    t.after(showTypedFields("one", (gap, field) => (gap === GAP && field === "text" ? "typing" : undefined)));
    prompt(DRAFT);
    assert.deepEqual(offered("text", "typing"), ["+drafted"]);
    assert.deepEqual(offered("text", "drafted"), ["-typing"], "saved before the draft: the field shows the draft");
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"], "nothing was typed there");
  });

  test("a field the user emptied gets the draft beside it, and what is typed in another opening plays no part", (t) => {
    const { prompt } = page(t);
    const end = showTypedFields("one", () => "");
    const endOther = showTypedFields("two", () => "of another project");
    end(); // Fill of the project before goes away after the next one is there.
    prompt(DRAFT);
    assert.deepEqual(offered("text", "drafted"), ["-mine"]);
    endOther();
    t.after(showTypedFields("one", () => ""));
    prompt({ text: "drafted 2", negative: "not drafted 2", by: BY });
    assert.deepEqual(offered("text", ""), ["+drafted 2", "-mine"]);
  });

  test("another project, a reopened one and the first version offer nothing; a version missed in between does", (t) => {
    const { show, prompt } = page(t, null);
    prompt(MINE);
    show(view([record(GAP, DRAFT)], "two"));
    show(null);
    show(view([record(GAP, { ...DRAFT, text: "drafted 2" })], "three"));
    nothing();
    prompt(MINE);
    // Read again after the connection was gone: the same opening, with other changes in the same version.
    show(view([record("b->c", MINE), record(GAP, DRAFT)]));
    assert.deepEqual([...useUi.getState().offeredDrafts.keys()], [GAP]);
  });

  test("the gap inside a split one gets its own offer, a gap that is gone none", (t) => {
    const { show } = page(t, view([record(GAP, MINE, [record("a->k", MINE)]), record("b->c", MINE)]));
    show(view([record(GAP, MINE, [record("a->k", DRAFT)])]));
    assert.deepEqual([...useUi.getState().offeredDrafts.keys()], ["a->k"]);
    assert.deepEqual(offered("text", "drafted", "a->k"), ["-mine"]);
  });

  test("a second draft ends the offer of an old one and keeps the user's text once", (t) => {
    const { prompt } = page(t);
    useUi.getState().setDraftMeta(GAP, { style: "old" });
    prompt(DRAFT);
    assert.deepEqual(useUi.getState().draftMetadata.get(GAP), {}, "what an earlier draft said is not shown beside this one");
    prompt({ text: "drafted 2", negative: "not drafted 2", by: BY });
    assert.deepEqual(offered("text", "drafted 2"), ["-mine"]);
    assert.deepEqual(offered("negative", "not drafted 2"), ["-not mine"]);
  });

  test("when Fill's draft save is refused while the assistant writes to the same gap, both user texts stay offered (point 22)", (t) => {
    const { prompt } = page(t);
    const ui = useUi.getState();
    const write = Symbol("fill draft");
    for (const field of PROMPT_FIELDS) {
      const draft = { value: DRAFT[field], by: BY, meta: {} };
      ui.startOfferUse(GAP, field, { used: { text: draft, draft }, replaced: { value: MINE[field], by: null, meta: {} }, write });
    }
    const over = noteOwnWrite({ opening: "one", gap: GAP, texts: { text: DRAFT.text, negative: DRAFT.negative }, by: BY });

    // Assistant writes to the same gap before Fill's save is refused.
    const assistant = { text: "written by assistant", negative: "not wanted by assistant", by: null };
    prompt(assistant);
    // Fill's save is refused (4xx): nothing of Fill's draft went in.
    over(false);
    for (const field of PROMPT_FIELDS) {
      ui.changeOffers(GAP, field, (offers) => endUse(offers, write, false, assistant[field]));
    }

    assert.deepEqual(offered("text", assistant.text), ["-mine"]);
    assert.deepEqual(offered("negative", assistant.negative), ["-not mine"]);

    // Put back of the user's text offers the assistant's text as another text (+), never as the user's (-).
    putBack(prompt, MINE.text, assistant.text);
    assert.deepEqual(offered("text", MINE.text), [`+${assistant.text}`]);
    prompt({ ...assistant, text: "written by assistant 2" });
    assert.deepEqual(offered("text", "written by assistant 2"), ["-mine"]);
  });
});
