// A text that something else than this page saves (point 21), as the assistant's draft_gap_prompt and set_gap_prompt
// do: the page sees only the project change. Which changes offer the replaced text with Put back, and which do not.
import { QueryClient } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { beforeEach, describe, test } from "node:test";
import { type CoreKey, keys } from "../../src/core/coreLaunch.ts";
import type { ProjectView } from "../../src/core/projectRead.ts";
import { useUi } from "../../src/state/ui.ts";
import {
  type DraftedTexts, type OfferText, PROMPT_FIELDS, type PromptField, afterNewDraft, endUse, linesNow, offersDraft,
} from "../../src/workspaces/fill/draftedTexts.ts";
import { showTypedFields, watchOutsideTexts } from "../../src/workspaces/fill/outsideTexts.ts";
import { type SentWrite, promptWritesOf } from "../../src/workspaces/fill/promptWrites.ts";

const BY = "prompt.test@1";
const GAP = "a->b";
const MINE = { text: "mine", negative: "not mine", by: null };
const DRAFT = { text: "drafted", negative: "not drafted", by: BY };
interface Prompt { text: string; negative: string; by: string | null }

const record = (key: string, prompt: Prompt, children: unknown[] = []) => {
  const [after, before] = key.split("->");
  return { after, before, prompt, children };
};
type GapRecord = ReturnType<typeof record>;
const view = (gaps: GapRecord[], opening = "one") => ({ opening, gaps });
type View = ReturnType<typeof view>;

let ids = 0;
/** A request of this page that goes out now. `end` is its answer, or with "lost" or "refused" how it failed. */
function ownWrite(texts: DraftedTexts, { by = null, stays, gap = GAP, opening = "one", onIn = () => {} }: {
  by?: string | null; stays?: SentWrite["stays"]; gap?: string; opening?: string; onIn?: () => void;
} = {}) {
  const writes = promptWritesOf(opening);
  const write = writes.begin({ id: `w-${(ids += 1)}`, gap, texts, by, onIn, ...(stays && { stays }) });
  const end = (how: "answered" | "lost" | "refused" = "answered") => {
    if (how === "refused") writes.refused(write);
    else if (how === "lost") writes.unanswered(write);
    else writes.answered(write, { opening, revision: write.revision ?? revision });
  };
  return { write, end };
}

/** The core's revision: each version the page gets here is a new one. */
let revision = 0;

/**
 * The page's project cache with Fill's store. `show` is a version of the project that arrives; it names the last write
 * of each prompt field, as the core does: `own` when that write brought it, else nobody. `outside` says who wrote which
 * fields when the texts do not tell: the same words again, or a negative prompt alone; "unnamed" that nothing is named.
 */
function page(t: { after: (fn: () => void) => void }, first: View | null = view([record(GAP, MINE)]), firstBy?: string) {
  const queries = new QueryClient();
  const core = "launch-test" as CoreKey;
  let named: Record<string, ProjectView["promptWrites"][number]> = {};
  let texts: Record<string, string> = {};
  const show = (now: View | null, own?: SentWrite, outside?: { fields: readonly PromptField[]; by: string | null } | "unnamed") => {
    revision += 1;
    const next: Record<string, string> = {};
    const walk = (gaps: readonly unknown[]) => {
      for (const { after = "", before = "", prompt, children } of gaps as GapRecord[]) {
        for (const field of PROMPT_FIELDS) {
          const key = `${field} ${after}->${before}`;
          next[key] = prompt[field];
          const byOwn = own?.gap === `${after}->${before}` && own.texts[field] !== undefined;
          const said = `${after}->${before}` === GAP && outside !== "unnamed" && outside?.fields.includes(field) ? outside : undefined;
          if (byOwn || said || (outside !== "unnamed" && (texts[key] ?? "") !== prompt[field])) {
            named[key] = { after, before, field, writeId: byOwn ? own.id : null, by: byOwn ? own.by : (said ?? prompt).by, revision };
          }
        }
        walk(children);
      }
    };
    walk(now?.gaps ?? []);
    texts = next;
    named = Object.fromEntries(Object.entries(named).filter(([key]) => key in next)); // a gap's writes go with it
    queries.setQueryData(keys.project(core), now && {
      opening: now.opening, revision, promptWrites: Object.values(named), project: { gaps: now.gaps, cuts: ["a", "b", "c"].map((id) => ({ id })) },
    });
  };
  if (first) {
    show(first);
    // Only with `firstBy` were its texts written in this opening, by that one.
    named = firstBy === undefined ? {} : Object.fromEntries(Object.entries(named).map(([key, write]) => [key, { ...write, by: firstBy }]));
    const cached = queries.getQueryData<ProjectView>(keys.project(core));
    queries.setQueryData(keys.project(core), { ...cached, promptWrites: Object.values(named) });
  }
  t.after(watchOutsideTexts(queries, core));
  t.after(() => queries.clear());
  return {
    show,
    prompt: (now: Prompt, own?: { write: SentWrite }, outside?: Parameters<typeof show>[2]) => show(view([record(GAP, now)]), own?.write, outside),
  };
}

/** What is offered beside the field while it holds `shown`: `+` a draft, `-` a replaced text. */
const offered = (field: PromptField, shown: string, gap = GAP): string[] => {
  const offers = useUi.getState().offeredDrafts.get(gap)?.[field];
  return offers ? linesNow(offers, shown).filter(({ text }) => text.value !== shown).map((line) => `${offersDraft(line) ? "+" : "-"}${line.text.value}`) : [];
};
/** Whom the page knows as the writer of the field's text, as Fill asks it before a draft goes in. */
const writer = (field: PromptField) => promptWritesOf("one").writer(GAP, field, revision);
const nothing = () => assert.equal(useUi.getState().offeredDrafts.size, 0);

describe("a text saved from outside the page (point 21)", () => {
  beforeEach(() => {
    useUi.getState().resetProjectState();
    promptWritesOf("none"); // the next test starts without the writes of this one
  });

  test("offers both texts of the user, also when Fill is not on screen", (t) => {
    page(t).prompt(DRAFT);
    for (const field of PROMPT_FIELDS) assert.deepEqual(offered(field, DRAFT[field]), [`-${MINE[field]}`]);
    assert.equal(writer("negative"), BY, "Fill's next draft knows it for a draft");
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

  test("a negative prompt that changes alone goes by who wrote it, not by who wrote the prompt beside it", (t) => {
    const { prompt } = page(t, view([record(GAP, { ...DRAFT, negative: "not mine" })]));
    prompt({ ...DRAFT, negative: "not written" }, undefined, { fields: ["negative"], by: null });
    assert.deepEqual(offered("text", "drafted"), []);
    assert.deepEqual(offered("negative", "not written"), ["-not mine"]);
    assert.equal(writer("negative"), null);
    prompt(DRAFT, undefined, { fields: ["negative"], by: BY });
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"]);
    assert.equal(writer("negative"), BY);
    assert.equal(promptWritesOf("one").writer(GAP, "negative", revision - 1), null, "not known for a version from before it");
  });

  test("the first version says who wrote a negative prompt in this opening; without that Put back is offered", (t) => {
    const first = view([record(GAP, DRAFT)]);
    page(t, first, BY).prompt({ ...DRAFT, negative: "not written" });
    nothing();
    useUi.getState().resetProjectState();
    promptWritesOf("none");
    page(t, first).prompt({ ...DRAFT, negative: "not written" });
    assert.deepEqual(offered("negative", "not written"), ["-not drafted"]);
  });

  test("offers the user's texts when the assistant writes a prompt itself or another client saves one", (t) => {
    page(t).prompt({ text: "written", negative: "not written", by: null });
    assert.deepEqual(offered("text", "written"), ["-mine"]);
    assert.deepEqual(offered("negative", "not written"), ["-not mine"]);
    assert.equal(writer("negative"), null);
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
      const own = ownWrite({ text });
      prompt({ ...DRAFT, text, by: null }, own);
      own.end();
    }
    prompt({ ...DRAFT, text: "written 4", by: null });
    assert.deepEqual(offered("text", "written 4"), ["-drafted", "-mine"]);
  });

  /** Presses Put back on the line of `value` while the prompt holds `shown`. */
  const putBack = (prompt: ReturnType<typeof page>["prompt"], value: string, shown: string) => {
    const used = useUi.getState().offeredDrafts.get(GAP)?.text?.lines.find(({ text }) => text.value === value);
    assert.ok(used);
    const write = Symbol("put back");
    const own = ownWrite({ text: value });
    useUi.getState().startOfferUse(GAP, "text", { used, replaced: { value: shown, by: null, meta: {} }, write });
    prompt({ ...MINE, text: value }, own);
    own.end();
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

  test("a dismissed text knows the newest text from outside too, so Undo and Put back offer that as another one (#84)", (t) => {
    const { prompt } = page(t);
    prompt({ ...MINE, text: "w1" });
    const line = useUi.getState().offeredDrafts.get(GAP)?.text?.lines[0];
    assert.ok(line);
    useUi.getState().dismissOffer(GAP, "text", "w1", line);
    prompt({ ...MINE, text: "w2" });
    const [dismissed] = useUi.getState().dismissedOffers;
    assert.ok(dismissed);
    useUi.getState().undoDismissOffer(dismissed, "w2");
    assert.deepEqual(offered("text", "w2"), ["-mine"]);
    putBack(prompt, "mine", "w2");
    assert.deepEqual(offered("text", "mine"), ["+w2"]);
  });

  test("a dismissed text of the user's that comes back from outside stays the user's (#84)", (t) => {
    const { prompt } = page(t);
    prompt({ ...MINE, text: "w1" });
    const line = useUi.getState().offeredDrafts.get(GAP)?.text?.lines[0];
    assert.ok(line);
    useUi.getState().dismissOffer(GAP, "text", "w1", line);
    prompt(MINE);
    prompt({ ...MINE, text: "w2" });
    const [dismissed] = useUi.getState().dismissedOffers;
    assert.ok(dismissed);
    useUi.getState().undoDismissOffer(dismissed, "w2");
    assert.deepEqual(offered("text", "w2"), ["-mine"]);
  });

  test("an older text of the user's knows it too, after an edit or typing in between", (t) => {
    const { prompt } = page(t);
    prompt({ ...MINE, text: "w1" });
    const own = ownWrite({ text: "edited" });
    prompt({ ...MINE, text: "edited" }, own);
    own.end();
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
    const own = ownWrite({ text: "second" });
    prompt({ ...MINE, text: "second" }, own);
    own.end();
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
    const own = ownWrite({ text: "newer" });
    prompt({ ...MINE, text: "w1" });
    own.end(); // It was saved before w1, so the field shows w1 now.
    prompt({ ...MINE, text: "w2" });
    putBack(prompt, "newer", "w2");
    assert.deepEqual(offered("text", "newer"), ["+w2"]);
    prompt({ ...MINE, text: "w3" });
    assert.deepEqual(offered("text", "w3"), ["-newer"]);
  });

  test("a text that may be the user's own is offered as a replaced one after Put back of an older one", (t) => {
    const { prompt } = page(t);
    prompt({ ...MINE, text: "w1" });
    const own = ownWrite({ text: "newer" });
    own.end("lost");
    prompt({ ...MINE, text: "newer" }, own);
    putBack(prompt, "mine", "newer");
    assert.deepEqual(offered("text", "mine"), ["-newer"]);
    prompt({ ...MINE, text: "w2" });
    assert.deepEqual(offered("text", "w2"), ["-mine", "-newer"]);
  });

  test("a save of the user's whose answer was lost is known, and like any save offers nothing for the text before it (#84)", (t) => {
    const { prompt } = page(t);
    const own = ownWrite({ text: "newer" });
    own.end("lost");
    prompt({ ...MINE, text: "newer" }, own);
    nothing();
    prompt({ ...MINE, text: "written" });
    assert.deepEqual(offered("text", "written"), ["-newer"]);
  });

  test("a text from outside that the user has typed the same is the user's", (t) => {
    const { prompt } = page(t);
    const end = showTypedFields("one", (_gap, field) => (field === "negative" ? "not typed" : undefined));
    prompt({ ...MINE, negative: "not typed" });
    end();
    assert.deepEqual(offered("negative", "not typed"), []);
    prompt({ ...MINE, negative: "not written" });
    assert.deepEqual(offered("negative", "not written"), ["-not typed"]);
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
    const own = ownWrite({ text: "drafted", negative: "not drafted" }, { by: BY });
    prompt(DRAFT, own);
    own.end();
    nothing();
    // The user's own negative prompt, saved under the `by` of an earlier draft.
    const saved = ownWrite({ negative: "typed" });
    prompt({ ...DRAFT, negative: "typed" }, saved);
    nothing();
    // The next change is not the page's any more, although the answer is not there yet.
    prompt({ ...DRAFT, negative: "not drafted 2" });
    saved.end();
    assert.deepEqual(offered("negative", "not drafted 2"), ["-typed"]);
  });

  test("a write to another gap or in another opening does not hide a draft", (t) => {
    const { prompt } = page(t);
    const texts = { text: "drafted", negative: "not drafted" };
    ownWrite(texts, { by: BY, opening: "two" });
    ownWrite(texts, { by: BY, gap: "b->c" });
    prompt(DRAFT);
    assert.deepEqual(offered("text", "drafted"), ["-mine"]);
    assert.deepEqual(offered("negative", "not drafted"), ["-not mine"]);
  });

  test("a save of the user's that the draft overtook is what is offered", (t) => {
    const { prompt } = page(t);
    const own = ownWrite({ text: "newer" });
    prompt(DRAFT);
    own.end();
    assert.deepEqual(offered("text", "drafted"), ["-newer"], "it was saved before the draft");
    assert.deepEqual(offered("text", "newer"), ["+drafted"], "it was saved after the draft");
  });

  test("a negative prompt replaced right before the user's own prompt went in is offered, though nobody is named", (t) => {
    const { prompt } = page(t);
    const own = ownWrite({ text: "newer" });
    prompt({ text: "newer", negative: "not drafted", by: null }, own);
    own.end();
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

  test("a gap that was deleted and comes back without its writes has no known writer", (t) => {
    const { show, prompt } = page(t);
    prompt(DRAFT);
    assert.equal(writer("negative"), BY);
    show({ opening: "one", gaps: [] });
    show(view([record(GAP, DRAFT)]), undefined, "unnamed");
    assert.equal(writer("negative"), null);
    assert.equal(writer("text"), BY, "the project itself says who wrote the prompt");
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
    const own = ownWrite({ text: DRAFT.text, negative: DRAFT.negative }, { by: BY });

    // Assistant writes to the same gap before Fill's save is refused.
    const assistant = { text: "written by assistant", negative: "not wanted by assistant", by: null };
    prompt(assistant);
    // Fill's save is refused (4xx): nothing of Fill's draft went in.
    own.end("refused");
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

/** Every case for each field: the negative prompt has no writer in the project. */
for (const field of PROMPT_FIELDS) {
  describe(`a write is settled by the version that names it (${field}, #89)`, () => {
    beforeEach(() => {
      useUi.getState().resetProjectState();
      promptWritesOf("none");
    });

    /** The page with "mine" in the field; `take` is what the core has, `show` lets the page read it. */
    const setup = (t: { after: (fn: () => void) => void }) => {
      const other = field === "text" ? { negative: "" } : { text: "" };
      const of = (value: string, by: string | null = null) => ({ ...other, [field]: value, by }) as Prompt;
      const { prompt } = page(t, view([record(GAP, of("mine"))]));
      let shown = "mine";
      const outside = (value: string, by: string | null = null) => {
        shown = value;
        prompt(of(value, by), undefined, { fields: [field], by });
      };
      const arrive = ({ write }: { write: SentWrite }) => {
        shown = write.texts[field] ?? "";
        prompt(of(shown, write.by), { write });
      };
      const save = (value: string) => {
        const own = ownWrite({ [field]: value });
        arrive(own);
        own.end();
      };
      const lines = (value = shown) => offered(field, value);
      /** A button's text goes out as `handleUseOffer` sends it; `by` wrote the text in the field. */
      const press = (value: string, by: string | null = null) => {
        const used = linesNow(useUi.getState().offeredDrafts.get(GAP)?.[field] ?? { lines: [] }, shown).find(({ text }) => text.value === value);
        assert.ok(used, `"${value}" is offered`);
        const write = Symbol("press");
        useUi.getState().startOfferUse(GAP, field, { used, replaced: { value: shown, by, meta: {} }, write });
        return ownWrite({ [field]: value }, {
          by: used.text.by,
          onIn: () => useUi.getState().changeOffers(GAP, field, (offers) => endUse(offers, write, true, value)),
        });
      };
      /** A draft goes in by itself as `handleDraftPrompt` sends it, over `shown`; with `typed` in the field it is offered. */
      const draft = (value: string, typed = false) => {
        const text: OfferText = { value, by: BY, meta: {} };
        const write = Symbol("draft");
        useUi.getState().startOfferUse(GAP, field, { used: { text, draft: text }, replaced: { value: shown, by: null, meta: {} }, write });
        return ownWrite({ [field]: value }, {
          by: BY,
          onIn: () => useUi.getState().changeOffers(GAP, field, (offers) =>
            afterNewDraft(endUse(offers, write, true, value), typed ? { text, draft: text } : undefined)),
        });
      };
      return { outside, arrive, save, press, draft, lines };
    };

    test("a press whose answer is lost stays Put back, twice in a row, whichever comes first", (t) => {
      const { outside, arrive, save, press, lines } = setup(t);
      outside("drafted", BY);
      save("edited");
      const pressed = (value: string, versionFirst: boolean) => {
        const own = press(value);
        if (versionFirst) arrive(own);
        own.end("lost");
        if (!versionFirst) arrive(own);
      };
      for (const versionFirst of [false, true, false]) {
        pressed("mine", versionFirst);
        assert.deepEqual(lines(), ["-edited"]);
        pressed("edited", versionFirst);
        assert.deepEqual(lines(), ["-mine"]);
      }
    });

    test("an automatic draft whose answer is lost ends the older suggestion, also beside an unsaved text", (t) => {
      const { outside, arrive, press, draft, lines } = setup(t);
      outside("old draft", BY);
      const back = press("mine");
      arrive(back);
      back.end();
      assert.deepEqual(lines(), ["+old draft"]);
      const first = draft("new draft");
      first.end("lost");
      assert.deepEqual(lines("mine"), ["+old draft"], "nothing says yet that it is in");
      arrive(first);
      assert.deepEqual(lines(), ["-mine"]);

      const again = press("mine");
      arrive(again);
      again.end();
      const end = showTypedFields("one", () => "typing");
      const second = draft("newest draft", true);
      second.end("lost");
      arrive(second);
      end();
      assert.deepEqual(lines("typing"), ["+newest draft", "-mine"]);
    });

    test("the words the user once saved are another text when a plugin saves them", (t) => {
      const { outside, arrive, save, press, lines } = setup(t);
      save("second");
      outside("mine", BY);
      const back = press("second");
      arrive(back);
      back.end();
      assert.deepEqual(lines(), ["+mine"]);
    });

    test("words that just arrived are the user's once the user saves the same", (t) => {
      const { outside, save, lines } = setup(t);
      outside("written", BY);
      save("written");
      outside("written 2", BY);
      assert.deepEqual(lines(), ["-written", "-mine"]);
    });

    test("words of the user's stay the user's when something else writes the same over them or while they are offered", (t) => {
      const { outside, lines } = setup(t);
      outside("mine");
      outside("written");
      outside("mine");
      outside("written 2");
      assert.deepEqual(lines(), ["-mine"]);
    });

    test("words of the user's stay the user's when a plugin writes the same over them", (t) => {
      const { outside, lines } = setup(t);
      outside("mine", BY);
      nothing();
      outside("drafted", BY);
      assert.deepEqual(lines(), ["-mine"]);
    });

    test("words typed and not saved yet stay the user's when a plugin saves the same", (t) => {
      const { outside, lines } = setup(t);
      const end = showTypedFields("one", (_gap, of) => (of === field ? "typed" : undefined));
      outside("typed", BY);
      end();
      outside("drafted", BY);
      assert.deepEqual(lines(), ["-typed"]);
    });

    test("words of the user's stay the user's when a draft of this page has the same ones (#84)", (t) => {
      const { outside, arrive, lines } = setup(t);
      const own = ownWrite({ [field]: "mine" }, { by: BY, stays: { [field]: null } });
      arrive(own);
      own.end();
      assert.equal(writer(field), null);
      outside("written");
      assert.deepEqual(lines(), ["-mine"]);
    });

    test("a text from outside that the user edited and changed back, unsaved, is the user's (#84)", (t) => {
      const { outside, lines } = setup(t);
      outside("written");
      const end = showTypedFields("one", (_gap, of) => (of === field ? "written" : undefined));
      outside("written 2");
      assert.deepEqual(lines("written"), ["+written 2", "-mine"], "it stays in the field");
      end();
      assert.ok(lines().includes("-written"));
    });

    test("an older save that lands on the same words from outside makes them the user's", (t) => {
      const { outside, arrive, save, lines } = setup(t);
      const older = ownWrite({ [field]: "older" });
      older.end("lost");
      save("newer");
      outside("older", BY);
      arrive(older);
      outside("written");
      assert.deepEqual(new Set(lines()), new Set(["-older", "-newer"]));
    });

    for (const by of [BY, null]) test(`a text offered with Put back stays when ${by ? "a plugin" : "somebody"} writes the same words and another one is put back (#84)`, (t) => {
      const { outside, arrive, save, press, lines } = setup(t);
      const ui = useUi.getState();
      outside("written", BY);
      save("second");
      outside("written 2", BY);
      assert.deepEqual(lines(), ["-second", "-mine"]);
      const second = useUi.getState().offeredDrafts.get(GAP)?.[field]?.lines[0];
      assert.ok(second);
      if (by === null) ui.dismissOffer(GAP, field, "written 2", second);
      outside("mine", by);
      const [dismissed] = useUi.getState().dismissedOffers;
      if (dismissed) ui.undoDismissOffer(dismissed, "mine");
      const own = press("second", by);
      arrive(own);
      own.end();
      assert.deepEqual(lines(), ["-mine"]);
      outside("written 3", BY);
      assert.deepEqual(new Set(lines()), new Set(["-second", "-mine"]));
    });

    test("a text from outside that equals a refused draft hides nothing", (t) => {
      const { outside, draft, lines } = setup(t);
      const own = draft("same words");
      outside("same words", BY);
      own.end("refused");
      assert.deepEqual(lines(), ["-mine"]);
      outside("written");
      assert.deepEqual(lines(), ["-mine"]);
    });

    test("a lost press that something overwrote unseen, or that never got there, keeps every text of the user's", (t) => {
      const { outside, save, press, lines } = setup(t);
      outside("written");
      save("edited");
      press("mine").end("lost");
      assert.deepEqual(lines(), ["-mine"], "never there: as before the press");
      outside("written 2");
      assert.deepEqual(new Set(lines()), new Set(["-mine", "-edited"]));
    });

    test("an older save that lands after a newer one replaces it: the newer text is offered", (t) => {
      const { arrive, save, lines } = setup(t);
      const older = ownWrite({ [field]: "older" });
      older.end("lost");
      save("newer");
      nothing();
      arrive(older);
      assert.deepEqual(lines(), ["-newer"]);
    });

    test("a save still on its way is offered when the words before it are written again over it", (t) => {
      const { outside, lines } = setup(t);
      const own = ownWrite({ [field]: "newer" });
      outside("written");
      outside("mine");
      assert.ok(lines().includes("-newer"));
      own.end();
      assert.ok(lines().includes("-newer"));
    });

    test("what follows a write is done once", (t) => {
      const { arrive } = setup(t);
      let times = 0;
      const own = ownWrite({ [field]: "saved" }, { onIn: () => (times += 1) });
      arrive(own);
      arrive(own);
      own.end();
      assert.equal(times, 1);
    });
  });
}

test("a draft of which something else replaced one text before the page saw it is in: that text is offered, the other settled", (t) => {
  useUi.getState().resetProjectState();
  promptWritesOf("none");
  const { prompt } = page(t);
  const own = ownWrite({ text: "typed", negative: "not typed" });
  own.end("lost");
  prompt({ text: "typed", negative: "not written", by: null }, { write: { ...own.write, texts: { text: "typed" } } });
  assert.deepEqual(offered("text", "typed"), []);
  assert.deepEqual(offered("negative", "not written"), ["-not typed"]);
});
