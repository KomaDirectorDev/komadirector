/**
 * Texts of a gap that something else than this page saved (point 21): the assistant's `draft_gap_prompt` and
 * `set_gap_prompt`, or another client. They go through the core, so the page only sees the project change, and the
 * project does not say who made it. Every version the page gets is compared with the one before, whatever is on screen,
 * and a replaced text is offered with **Put back** by the rule and the functions of Fill's own drafts
 * (`draftedTexts.ts`).
 */
import type { QueryClient } from "@tanstack/react-query";
import { type CoreKey, keys } from "../../core/coreLaunch.ts";
import type { ProjectView } from "../../core/projectRead.ts";
import { useUi } from "../../state/ui.ts";
import {
  type DraftedTexts, type OfferText, PROMPT_FIELDS, type PromptField, afterNewDraft, draftLines, endUse, isPluginDraft, keepReplaced, linesNow, withNewestDraft,
} from "./draftedTexts.ts";
import { gapEnds, gapKey } from "./model.ts";

type Gaps = ProjectView["project"]["gaps"];
type SavedPrompt = Gaps[number]["prompt"];

/** A request of this page that writes a gap's texts. */
export interface OwnWrite {
  /** The opening it names. */
  opening: string;
  gap: string;
  texts: DraftedTexts;
  /** As in the project's `Prompt.by`: null for the user. */
  by: string | null;
}

/** A write with the texts that no version of the project has shown yet. */
interface NotedWrite extends Omit<OwnWrite, "texts"> {
  unseen: Partial<Record<PromptField, string>>;
  /** Its answer never came, so it can still go in, or never did. */
  lost: boolean;
}

/** The writes on their way and the lost ones of the newest opening, oldest first. */
const ownWrites = new Set<NotedWrite>();

/**
 * Notes a write right before its request, so the change is known as the page's own. Call the answer once the request
 * is over, with true when it was lost: whether the text went in is not known then.
 */
export function noteOwnWrite({ opening, gap, texts, by }: OwnWrite): (lost?: boolean) => void {
  for (const old of ownWrites) if (old.lost && old.opening !== opening) ownWrites.delete(old);
  const write: NotedWrite = { opening, gap, by, unseen: { ...texts }, lost: false };
  ownWrites.add(write);
  return (lost = false) => {
    if (lost) write.lost = true;
    else ownWrites.delete(write);
  };
}

/** Reads what the user typed in a field and the project does not have yet; undefined when there is nothing. */
export type ReadTyped = (gap: string, field: PromptField) => string | undefined;
let typedFields: { opening: string; read: ReadTyped } | null = null;

/** Lets the prompt fields of `opening` say what is typed in them, until the returned function is called. */
export function showTypedFields(opening: string, read: ReadTyped): () => void {
  const fields = { opening, read };
  typedFields = fields;
  return () => {
    if (typedFields === fields) typedFields = null;
  };
}

const writesTo = (opening: string, gap: string, field: PromptField, lost: boolean): NotedWrite[] =>
  [...ownWrites].filter((write) => write.lost === lost && write.opening === opening && write.gap === gap && write.unseen[field] !== undefined);

/** Whether `by` matches `now.by` for `field` (`negative` writes do not carry `by` independently). */
const sameWriter = (field: PromptField, by: string | null | undefined, now: SavedPrompt): boolean =>
  field !== "text" || (by ?? null) === (now.by ?? null);

/** Takes the text off the page's own write that brought it, if one did. */
function takeOwn(opening: string, gap: string, field: PromptField, now: SavedPrompt): boolean {
  const own = writesTo(opening, gap, field, false).find((write) => write.unseen[field] === now[field] && sameWriter(field, write.by, now));
  if (own) delete own.unseen[field];
  return own !== undefined;
}

/**
 * The text that the user has in the field, or that is on its way from there, while the project got another one: it can
 * still go in after it. Undefined when the field just shows the project.
 */
function heldText(opening: string, gap: string, field: PromptField): { value: string; by: string | null } | undefined {
  const typed = typedFields?.opening === opening ? typedFields.read(gap, field) : undefined;
  if (typed !== undefined) return { value: typed, by: null };
  const sent = writesTo(opening, gap, field, false).at(-1);
  return sent && { value: sent.unseen[field] ?? "", by: sent.by };
}

/** Every gap's prompt by gap key, also of the gaps inside a split one. */
function promptsOf(gaps: Gaps, all = new Map<string, SavedPrompt>()): Map<string, SavedPrompt> {
  for (const gap of gaps) {
    all.set(gapKey(gap.after, gap.before), gap.prompt);
    promptsOf(gap.children, all);
  }
  return all;
}

/**
 * The texts in the project that surely came from outside, by field and gap. When the assistant writes several times in
 * a row, its own earlier text looks like the user's (`by` null) but is not offered.
 */
type OutsideTexts = Map<string, string>;

/** Sentinel for a line with no outside draft; `afterUse` in draftedTexts.ts treats empty `draft.value` as no draft. */
const NO_DRAFT: OfferText = { value: "", by: null, meta: {} };

/** Offers what a change from outside replaced in one gap. `imported`: the gap came with its cuts, so its text is no one's change. */
function noteGap(opening: string, gap: string, was: SavedPrompt | undefined, now: SavedPrompt, outside: OutsideTexts, imported: boolean): void {
  const ui = useUi.getState();
  const changed: PromptField[] = [];
  const kept: PromptField[] = [];
  for (const field of PROMPT_FIELDS) {
    const before = was?.[field] ?? "";
    const value = now[field];
    if (before === value) continue;
    const key = `${field} ${gap}`;
    const fromOutside = outside.get(key) === before;
    outside.delete(key);
    if (imported || takeOwn(opening, gap, field, now)) continue;
    const held = heldText(opening, gap, field);
    // The user's own text can also come like this: typed the same, or saved by a request whose answer was lost.
    const maybeOwn =
      (held !== undefined && held.value === value && sameWriter(field, held.by, now)) ||
      writesTo(opening, gap, field, true).some((write) => write.unseen[field] === value && sameWriter(field, write.by, now));
    const openUse = ui.offeredDrafts.get(gap)?.[field]?.use;
    // A pending use whose answer was lost matches this refresh: apply its metadata, and settle+retire if automatic.
    if (maybeOwn && openUse !== undefined && openUse.used.text.value === value && sameWriter(field, openUse.used.text.by, now)) {
      if (field === "text" && !held) ui.setDraftMeta(gap, openUse.used.text.meta);
      if (openUse.automatic && !held) {
        ui.changeOffers(gap, field, (offers) => afterNewDraft(endUse(offers, openUse.write, true, value), undefined));
      }
      continue;
    }
    changed.push(field);
    if (!maybeOwn) outside.set(key, value);
    const recorded = ui.draftedNegative.get(gap);
    const savedBy = field === "text" ? (was?.by ?? null) : recorded && recorded.value === before ? recorded.by : null;
    const replaced: OfferText = {
      ...(held ?? { value: before, by: savedBy }),
      meta: field === "text" ? (ui.draftMetadata.get(gap) ?? {}) : {},
    };
    const by = isPluginDraft(now.by) ? now.by : null;
    const arrived: OfferText = { value, by, meta: {} };
    const draft: OfferText = maybeOwn ? NO_DRAFT : arrived;
    const write = Symbol("outside");
    if (keepReplaced(replaced, value) && (held || !fromOutside)) {
      ui.startOfferUse(gap, field, { used: { text: arrived, draft }, replaced, write });
      kept.push(field);
    }
    // A text of the user's that is still in the field stays there, and the new one is offered beside it, as Fill's own draft is.
    const fresh = held && !held.by && held.value !== value ? draftLines({ [field]: value }, by, {})[field] : undefined;
    // While a text is held it can still go in, so the use stays open and the field tells.
    ui.changeOffers(gap, field, (offers) => {
      // Nothing is held: the field showed `before`, which settles a use that is still open from an earlier change.
      const settled = kept.includes(field) ? endUse(offers, write, true, value) : { lines: linesNow(offers, before) };
      const next = afterNewDraft(held ? offers : settled, fresh);
      return maybeOwn ? next : withNewestDraft(next, arrived);
    });
    if (field === "text" && !held) ui.setDraftMeta(gap, {});
    if (field === "negative") {
      // Changed alone, it can also be a written text under an old draft's `by`: Fill's own drafts take its writer as unknown.
      const sure = by !== null && (was?.text !== now.text || was.by !== now.by);
      ui.setDraftedNegative(gap, sure ? { value, by } : null);
    }
  }
  if (changed.length === 0) return;
  console.info(`fill: ${changed.join(" and ")} of a gap changed from outside the page; ${kept.length > 0 ? `Put back is kept for ${kept.join(" and ")}` : "no text of the user was replaced"}`);
}

/**
 * Compares two versions of the project the page got one after the other, and offers what a change from outside
 * replaced. Nothing for the first version, or for two different openings: what was there before is not known.
 */
function noteOutsideTexts(was: ProjectView | null | undefined, now: ProjectView | null | undefined, outside: OutsideTexts): void {
  if (!was || !now || was.opening !== now.opening) {
    outside.clear();
    return;
  }
  const before = promptsOf(was.project.gaps);
  const cuts = new Set(was.project.cuts.map((cut) => cut.id));
  for (const [gap, prompt] of promptsOf(now.project.gaps)) {
    const old = before.get(gap);
    if (old !== prompt) noteGap(now.opening, gap, old, prompt, outside, !old && !gapEnds(gap).every((end) => cuts.has(end)));
  }
}

/** Looks at every version of the project the page gets from `core`, until the returned function is called. */
export function watchOutsideTexts(queryClient: QueryClient, core: CoreKey): () => void {
  const key = keys.project(core);
  const hash = JSON.stringify(key);
  const read = () => queryClient.getQueryData<ProjectView | null>(key);
  const outside: OutsideTexts = new Map();
  let last = read();
  return queryClient.getQueryCache().subscribe((event) => {
    if (event.type !== "updated" || event.query.queryHash !== hash) return;
    const now = read();
    if (now === last) return;
    const was = last;
    last = now;
    noteOutsideTexts(was, now, outside);
  });
}
