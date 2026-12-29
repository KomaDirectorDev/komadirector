/**
 * The two texts of a gap's prompt, the prompt and the negative prompt: what is typed, and the one way both
 * are saved. Leaving the field, Save, leaving Fill or the app (`frame/leaving.ts`), Generate and Regenerate all go
 * through `save` first. A save writes the newest typed text, never one a slow caller read earlier; a job gets the
 * texts shown when the user asked for it.
 */
import { CoreError } from "@komadirector/core-client";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import type { Scoped } from "../../core/projectScope.ts";
import { type ProjectView, useGapActions, useOpeningNow, useShownOpening } from "../../core/queries.ts";
import { type FieldDraft, draftSaved, isUnsaved, stillToSave, typedValue } from "../../state/fieldDraft.ts";
import { trackProjectEdit, useProjectDraft } from "../../state/projectDrafts.ts";
import { type DraftedNegative, useUi } from "../../state/ui.ts";
import {
  type AnsweredDraft, type DraftedTexts, PROMPT_FIELDS, type PromptField, type PromptTexts, afterTyping, hasTexts, sortAnswered, sortDraft,
} from "./draftedTexts.ts";
import { gonePrompts } from "./droppedInputs.ts";
import { noteOwnWrite, showTypedFields } from "./outsideTexts.ts";
import { reportDropped } from "./useDroppedWithGap.ts";
import { type GapPair, type RefusedPrompt, gapEnds, refusedPromptTexts } from "./model.ts";

/** What the prompt fields show and how they are saved, for every gap of the project on screen. */
export interface PromptFields {
  /** The text to show and to send with a job: what the user typed until the project holds it, else the saved one. */
  valueOf(target: GapPair, field: PromptField): string;
  /** Whether the user typed something in one of the gap's fields that is not saved yet. */
  isTyped(target: GapPair): boolean;
  /**
   * Why typed texts are not saved, one line per gap and reason, `shown` first: the core refused them or could not be
   * reached. A line stays until its text is saved, also while the user types on or looks at another gap.
   */
  refusals(shown: GapPair): string[];
  /** A request that writes a prompt field is on its way. */
  saving: boolean;
  type(target: GapPair, field: PromptField, value: string): void;
  /**
   * Saves what is typed in `fields` of the gap (default both). When the core refuses it fails, the text stays typed and
   * `refusals` says why.
   */
  save(target: GapPair, fields?: readonly PromptField[]): Promise<void>;
  /** Both texts as they are now, also for a caller that started long ago: `valueOf` is as of its render. */
  textsNow(target: GapPair): PromptTexts;
  /**
   * Saves what the prompt plugin `by` drafted, in one change, and shows it; a text not given stays. Only over a text
   * that is still as in `started`, what `textsNow` said when the draft was asked for. The answer says which drafted
   * texts are in the fields now (`replace`) and which are not, because the text changed since (`offer`). It never
   * rejects: `failed` says why the write did not succeed. `onWrite` is called right before the request, if there is one.
   */
  saveDrafted(
    target: GapPair, drafted: DraftedTexts, by: string | null, started: PromptTexts, onWrite?: (before: WrittenOver) => void,
  ): Promise<SavedDraft>;
}

/** Who wrote each text of a gap: a plugin reference for an unchanged draft, or null for the user or when unknown. */
export type PromptWriters = Readonly<Record<PromptField, string | null>>;

/** What a draft is written over: the gap's texts right before the write, and which drafted texts are about to go in. */
export interface WrittenOver {
  texts: PromptTexts;
  /** Who wrote each text in `texts`, or null when the user wrote it or it cannot be known. */
  by: PromptWriters;
  /** The drafted texts about to be written over `texts`. */
  replace: DraftedTexts;
}

/** What became of a draft. */
export interface SavedDraft extends AnsweredDraft {
  /** Why the request failed. Nothing is in `replace` then, but a request whose answer was lost may have been taken. */
  failed?: Error;
}

/** Drafted texts being written, and what the user typed since (`TypedSince`). */
interface DraftWrite {
  gap: string;
  texts: DraftedTexts;
  typed: Set<PromptField>;
  seen: Set<PromptField>;
}

/** One request that writes a field: `by` is the plugin that drafted it, null for the user. */
interface FieldSave {
  value: string;
  by: string | null;
  opening: string;
  done: Promise<unknown>;
}

/** Typed texts by `keyOf`. */
type Drafts = Record<string, FieldDraft<string>>;

const keyOf = (target: GapPair, field: PromptField) => `${field} ${target.key}`;
const savedValue = (target: GapPair, field: PromptField) => target.gap?.prompt[field] ?? "";

/** The prompt fields of `allGaps`; `version` is the project they are drawn from. */
export function usePromptFields(allGaps: readonly GapPair[], version: ProjectView): PromptFields {
  const { setPrompt } = useGapActions();
  // A change names the opening rendered when the user acted.
  const opening = useShownOpening();
  const openingNow = useOpeningNow();
  /** Typed texts by field and gap. A draft outlives its request (`fieldDraft.ts`), so typing during a save is kept. */
  const [drafts, setDrafts] = useState<Drafts>({});
  /**
   * The newest `drafts`, also for a caller that started before they changed. A batch saves its gaps one after the
   * other; with the drafts of its click it would write an old text over one typed and saved meanwhile.
   */
  const latest = useRef<Drafts>({});
  const change = (update: (prev: Drafts) => Drafts) => {
    latest.current = update(latest.current);
    setDrafts(latest.current);
  };
  /** The fields whose last save failed, by `keyOf`: nobody waits for the save of a field that is left. */
  const [refused, setRefused] = useState<Record<string, RefusedPrompt>>({});
  const forgetRefusal = (...keys: string[]) => setRefused((prev) =>
    keys.some((key) => key in prev) ? Object.fromEntries(Object.entries(prev).filter(([key]) => !keys.includes(key))) : prev);
  /** The gaps and the version last drawn, for the same callers as `latest`. */
  const drawn = useRef({ allGaps, version });
  useLayoutEffect(() => {
    drawn.current = { allGaps, version };
  });
  // A text saved from outside goes by what is typed here at that moment (`outsideTexts.ts`).
  useLayoutEffect(() => showTypedFields(opening, (gap, field) => {
    const draft = latest.current[`${field} ${gap}`];
    return isUnsaved(draft) ? draft?.value : undefined;
  }), [opening]);
  const textsNow = (target: GapPair): PromptTexts => {
    const own = drawn.current.allGaps.find((gap) => gap.key === target.key) ?? target;
    const now = (field: PromptField) => typedValue(latest.current[keyOf(own, field)], drawn.current.version) ?? savedValue(own, field);
    return { text: now("text"), negative: now("negative") };
  };
  /** Who wrote `value` in `field`: a plugin ref if it is an unchanged draft, or null for the user or when unknown. */
  const writerOf = (target: GapPair, field: PromptField, value: string): string | null => {
    if (isUnsaved(latest.current[keyOf(target, field)])) return null;
    if (field === "text") {
      const saved = (drawn.current.allGaps.find((gap) => gap.key === target.key) ?? target).gap?.prompt;
      return saved?.text === value ? saved.by : null;
    }
    const recorded = useUi.getState().draftedNegative.get(target.key);
    return recorded && recorded.value === value ? recorded.by : null;
  };
  /** The last request per field and gap: the next one waits for it, so the core gets them in the order typed. */
  const saves = useRef(new Map<string, FieldSave>());
  /** The drafts being written: what the user typed on in the field before the answer is not offered again. */
  const draftWrites = useRef(new Set<DraftWrite>());
  /** Counts the requests that are over: `saves` alone draws nothing. */
  const [savesOver, setSavesOver] = useState(0);

  /**
   * Writes `values` after the requests before it for the same fields, and hands the saved version to `onSaved` first.
   * `pick` is asked once those are over, right before the request, and may leave some of `values` out.
   */
  const send = (
    target: GapPair, values: DraftedTexts, by: string | null, onSaved: (answer: Scoped) => void, pick: () => DraftedTexts = () => values,
  ): Promise<void> => {
    const written = PROMPT_FIELDS.flatMap((field) => (values[field] === undefined ? [] : [{ key: keyOf(target, field), value: values[field] }]));
    const before = written.flatMap(({ key }) => saves.current.get(key)?.done ?? []);
    const work = async (): Promise<void> => {
      if (before.length > 0) {
        console.info("fill: a prompt waits for the gap's previous one");
        // Waiting here is invisible to Save, which looks at requests; a refusal is reported to its own caller.
        const finishWait = trackProjectEdit();
        await Promise.allSettled(before).finally(finishWait);
      }
      const picked = pick();
      if (!hasTexts(picked)) return;
      // The project can show the write before its answer comes: it must not be taken for one from outside (point 21).
      const over = noteOwnWrite({ opening, gap: target.key, texts: picked, by });
      let answer: Scoped;
      try {
        answer = await setPrompt.mutateAsync({
          opening, after: target.after.id, before: target.before.id, ...picked, ...(picked.text !== undefined && { by }),
        });
      } catch (reason) {
        // Only a refusal says that nothing was written.
        over(!(reason instanceof CoreError && reason.status >= 400 && reason.status < 500));
        throw reason;
      }
      over();
      onSaved(answer);
    };
    const done = work();
    for (const { key, value } of written) {
      const entry: FieldSave = { value, by, opening, done };
      saves.current.set(key, entry);
      const forget = () => {
        if (saves.current.get(key) === entry) saves.current.delete(key);
        setSavesOver((n) => n + 1);
      };
      done.then(forget, forget);
    }
    return done;
  };

  const saveField = async (target: GapPair, field: PromptField): Promise<void> => {
    const key = keyOf(target, field);
    const draft = latest.current[key];
    if (!draft || !isUnsaved(draft)) return;
    const { value } = draft;
    // Save and then leaving the field ask for the same text twice: the second joins the first request.
    const last = saves.current.get(key);
    if (last && last.value === value && last.by === null && last.opening === opening) {
      await last.done;
      return;
    }
    let sent = false;
    // A refusal leaves the text in the field and unsaved. Drawn at once: Save looks for unsaved drafts as soon as
    // this resolves.
    const request = send(target, { [field]: value }, null, (answer) => flushSync(() => change((prev) => {
      // A newer text of the user is queued behind this one and decides what the project ends up with.
      const newest = saves.current.get(key);
      if (newest && newest.by === null && newest.value !== value) return prev;
      const next = draftSaved(prev[key], value, answer);
      if (next && next === prev[key]) console.info(`fill: the prompt (${field}) was typed on while it was saved; it is still unsaved`);
      return next ? { ...prev, [key]: next } : prev;
    })), () => {
      if (stillToSave(latest.current[key], value)) {
        sent = true;
        return { [field]: value };
      }
      console.info(`fill: a queued prompt (${field}) save was skipped; the field changed while it waited`);
      return {};
    });
    try {
      await request;
      if (sent) forgetRefusal(key);
    } catch (reason) {
      // The reason can quote a path: it is shown, not logged.
      console.info(`fill: a prompt (${field}) was not saved; it stays in its field`);
      setRefused((prev) => ({
        ...prev,
        [key]: { gap: target, negative: field === "negative", reason: reason instanceof Error ? reason.message : String(reason) },
      }));
      throw reason;
    }
  };

  const save = async (target: GapPair, fields = PROMPT_FIELDS): Promise<void> => {
    await Promise.all(fields.map((field) => saveField(target, field)));
  };

  const saveDrafted = async (target: GapPair, drafted: DraftedTexts, by: string | null, started: PromptTexts, onWrite?: (before: WrittenOver) => void): Promise<SavedDraft> => {
    let sorted: AnsweredDraft = { replace: {}, offer: drafted, typedOn: [] };
    let before = started;
    let failed: Error | undefined;
    let prevDraftedNeg: DraftedNegative | undefined;
    let nextDraftedNeg: DraftedNegative | null | undefined;
    const write: DraftWrite = { gap: target.key, texts: {}, typed: new Set(), seen: new Set() };
    draftWrites.current.add(write);
    const sent = send(target, drafted, by, (answer) => {
      // Typed while the draft was being saved: that text stays in its field too, and is saved after the draft.
      const shown = sortAnswered(sorted.replace, before, textsNow(target), write);
      sorted = { ...shown, offer: { ...sorted.offer, ...shown.offer } };
      const fields = PROMPT_FIELDS.filter((field) => shown.replace[field] !== undefined);
      const saved = { opening: answer.opening, revision: answer.revision };
      forgetRefusal(...fields.map((field) => keyOf(target, field)));
      change((prev) => ({
        ...prev,
        ...Object.fromEntries(fields.map((field) => [keyOf(target, field), { value: shown.replace[field] ?? "", saved }])),
      }));
    }, () => {
      before = textsNow(target);
      sorted = { ...sortDraft(drafted, started, before), typedOn: [] };
      write.texts = sorted.replace;
      if (hasTexts(sorted.replace)) {
        const writers = { text: writerOf(target, "text", before.text), negative: writerOf(target, "negative", before.negative) };
        onWrite?.({ texts: before, by: writers, replace: sorted.replace });
        // Recorded right before the write (after writerOf) so a lost answer still marks an unchanged draft, and never
        // for another opening than the shown one.
        if (sorted.replace.negative !== undefined && openingNow() === opening) {
          prevDraftedNeg = useUi.getState().draftedNegative.get(target.key);
          nextDraftedNeg = by ? { value: sorted.replace.negative, by } : null;
          useUi.getState().setDraftedNegative(target.key, nextDraftedNeg);
        }
      }
      return sorted.replace;
    });
    try {
      await sent;
    } catch (reason) {
      // A 4xx refusal wrote nothing: restore the prior negative-draft record unless something newer replaced it.
      if (
        nextDraftedNeg !== undefined
        && openingNow() === opening
        && reason instanceof CoreError && reason.status >= 400 && reason.status < 500
      ) {
        const current = useUi.getState().draftedNegative.get(target.key) ?? null;
        const stillOurs = nextDraftedNeg === null
          ? current === null
          : current !== null && current.value === nextDraftedNeg.value && current.by === nextDraftedNeg.by;
        if (stillOurs) useUi.getState().setDraftedNegative(target.key, prevDraftedNeg ?? null);
      }
      // The other text, which was changed, is offered all the same. The reason can quote a path: it is shown, not logged.
      console.info("fill: a drafted prompt was not saved, or its answer was lost");
      failed = reason instanceof Error ? reason : new Error(String(reason));
      sorted = { replace: {}, offer: sorted.offer, typedOn: [] };
    } finally {
      draftWrites.current.delete(write);
    }
    const kept = PROMPT_FIELDS.filter((field) => sorted.offer[field] !== undefined);
    if (kept.length > 0) console.info(`fill: ${kept.join(" and ")} changed since the draft was asked for; it stays and the draft is offered`);
    return { ...sorted, ...(failed && { failed }) };
  };

  const type = (target: GapPair, field: PromptField, value: string) => {
    const shown = textsNow(target)[field];
    for (const write of draftWrites.current) {
      const drafted = write.texts[field];
      if (write.gap !== target.key || drafted === undefined) continue;
      write.typed.add(field);
      if (drafted === shown || drafted === value) write.seen.add(field);
    }
    if (field === "negative" && value !== shown) useUi.getState().setDraftedNegative(target.key, null);
    useUi.getState().changeOffers(target.key, field, (offers) => (offers.lines.length > 0 || offers.use ? afterTyping(offers, shown, value) : offers));
    change((prev) => ({ ...prev, [keyOf(target, field)]: { value } }));
  };

  // Save sends a typed text like leaving its field does, for every gap that still has one.
  const draftOf = (field: PromptField) => {
    const typed = Object.entries(drafts).filter(([key, draft]) => key.startsWith(`${field} `) && isUnsaved(draft));
    return {
      dirty: typed.length > 0,
      commit: () => Promise.all(allGaps.map((gap) => saveField(gap, field))),
      content: typed.flatMap(([key, draft]) => [key, draft.value]),
      about: typed.flatMap(([key]) => gapEnds(key.slice(field.length + 1))),
    };
  };
  // A text of a gap that is gone cannot be saved: the user is told and gets it to copy. One whose save is under
  // way waits for the end of that.
  useEffect(() => {
    const { keys, inputs } = gonePrompts(drafts, { gaps: allGaps, records: version.project.gaps }, (key) => saves.current.has(key));
    if (keys.length === 0) return;
    reportDropped(inputs);
    change((prev) => Object.fromEntries(Object.entries(prev).filter(([key]) => !keys.includes(key))));
    forgetRefusal(...keys);
  }, [allGaps, drafts, savesOver, version]);
  const text = draftOf("text");
  const negative = draftOf("negative");
  useProjectDraft(text.dirty, { label: "a gap prompt (Save prompt)", commit: text.commit, content: text.content, about: text.about });
  useProjectDraft(negative.dirty, { label: "a negative prompt (Save prompt)", commit: negative.commit, content: negative.content, about: negative.about });

  return {
    valueOf: (target, field) => typedValue(drafts[keyOf(target, field)], version) ?? savedValue(target, field),
    isTyped: (target) => PROMPT_FIELDS.some((field) => isUnsaved(drafts[keyOf(target, field)])),
    type,
    refusals: (shown) => refusedPromptTexts(Object.values(refused), shown.key),
    saving: setPrompt.isPending,
    save,
    textsNow,
    saveDrafted,
  };
}
