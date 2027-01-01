/**
 * Texts of a gap that something else than this page saved (point 21): the assistant's `draft_gap_prompt` and
 * `set_gap_prompt`, or another client. They go through the core, so the page only sees the project change. The project
 * names the last write of each field: one that is not this page's own (`promptWrites.ts`) came from outside. Every
 * version the page gets is looked at, whatever is on screen, and a replaced text is offered with **Put back** by the rule
 * and the functions of Fill's own drafts (`draftedTexts.ts`).
 */
import type { QueryClient } from "@tanstack/react-query";
import { type CoreKey, keys } from "../../core/coreLaunch.ts";
import type { ProjectView } from "../../core/projectRead.ts";
import { useUi } from "../../state/ui.ts";
import {
  type OfferText, PROMPT_FIELDS, type PromptField, afterNewDraft, draftLines, endUse, isPluginDraft, keepReplaced, linesNow, withNewestDraft,
} from "./draftedTexts.ts";
import { gapEnds, gapKey } from "./model.ts";
import { type NamedWrite, promptWritesOf, writerIn } from "./promptWrites.ts";

type Gaps = ProjectView["project"]["gaps"];
type SavedPrompt = Gaps[number]["prompt"];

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

/** What the user has typed in the field and the project does not have yet. */
const typedText = (opening: string, gap: string, field: PromptField): string | undefined =>
  typedFields?.opening === opening ? typedFields.read(gap, field) : undefined;

/** A text and who wrote it, as in the project's `Prompt.by`. */
interface HeldText {
  value: string;
  by: string | null;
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
 * The fields whose text in the project surely came from outside, as `<field> <gap>`. When the assistant writes several
 * times in a row, its own earlier text looks like the user's (`by` null) but is not offered.
 */
type OutsideFields = Set<string>;

/** What the watcher knows of the versions before: whose the texts are, and the newest write it saw of each field. */
interface Seen {
  outside: OutsideFields;
  writes: Map<string, number>;
}

/** The last writes that a version names for the first time. */
interface NewWrites {
  /** The fields that were written, by anybody, and who wrote each: a plugin, or null for the user or when not known. */
  by: ReadonlyMap<string, string | null>;
  /** Those that a write of this page has now. */
  own: ReadonlyMap<string, NamedWrite>;
}

const fieldKey = (gap: string, field: PromptField) => `${field} ${gap}`;

/** Takes the writes that `now` names for the first time; one of this page's own is settled with that. */
function takeNewWrites(now: ProjectView, seen: Seen): NewWrites {
  const writers = new Map<string, string | null>();
  const own = new Map<string, NamedWrite>();
  const writes = promptWritesOf(now.opening);
  for (const { after, before, field, writeId, by, revision } of now.promptWrites) {
    const gap = gapKey(after, before);
    const key = fieldKey(gap, field);
    if (revision <= (seen.writes.get(key) ?? 0)) continue;
    seen.writes.set(key, revision);
    writers.set(key, by);
    const named = writeId === null ? undefined : writes.named(writeId, gap, field, { opening: now.opening, revision });
    if (named) own.set(key, named);
  }
  return { by: writers, own };
}

/** Offers what a change from outside replaced in one gap. `imported`: the gap came with its cuts, so its text is no one's change. */
function noteGap({ opening, revision }: ProjectView, gap: string, was: SavedPrompt | undefined, now: SavedPrompt, seen: Seen, written: NewWrites, imported: boolean): void {
  const ui = useUi.getState();
  const changed: PromptField[] = [];
  const kept: PromptField[] = [];
  const { outside } = seen;
  const writes = promptWritesOf(opening);
  for (const field of PROMPT_FIELDS) {
    const key = fieldKey(gap, field);
    const value = now[field];
    const own = written.own.get(key);
    // Whose the text before was, and whose this one is. The project keeps that itself only for the prompt.
    const noted = writes.writer(gap, field, revision);
    const savedBy = noted === undefined && field === "text" ? (was?.by ?? null) : (noted ?? null);
    const by = own ? writerIn(own.write, field) : written.by.has(key) || field === "negative" ? (written.by.get(key) ?? null) : now.by;
    if (own && !own.late) {
      outside.delete(key);
      writes.noteWriter(gap, field, by, revision);
      continue;
    }
    // A write of this page that this version shows to be in, but whose text here was replaced before the page saw it.
    const unseen = own ? undefined : [...written.own.values()].find(({ write }) => write.gap === gap && write.texts[field] !== undefined)?.write;
    const before = unseen?.texts[field] ?? was?.[field] ?? "";
    // A text on its way from here can still go in after the one that is there now.
    const sent = writes.onItsWay(gap, field);
    const onItsWay: HeldText | undefined = sent && { value: sent.texts[field] ?? "", by: writerIn(sent, field) };
    // The same words again: the text stays whose it was. Not when they went over one that was on its way.
    if (before === value && !(written.by.has(key) && onItsWay && onItsWay.value !== value)) {
      if (own) outside.delete(key);
      if (written.by.has(key)) writes.noteWriter(gap, field, own || isPluginDraft(savedBy) ? by : savedBy, revision);
      continue;
    }
    const fromOutside = outside.has(key) && !unseen;
    outside.delete(key);
    const typed = typedText(opening, gap, field);
    // Also without a named write, as after a gap was gone: who wrote the text before says nothing about this one.
    writes.noteWriter(gap, field, own || typed !== value ? by : null, revision);
    if (imported) continue;
    changed.push(field);
    // While the field just shows the project, nothing is held.
    const held: HeldText | undefined = typed === undefined ? onItsWay : { value: typed, by: null };
    // What the user has typed is the user's, also when the same words come from elsewhere.
    const isUsers = own !== undefined || typed === value;
    if (!isUsers) outside.add(key);
    const replaced: OfferText = {
      ...(held ?? { value: before, by: unseen ? writerIn(unseen, field) : savedBy }),
      meta: field === "text" ? (ui.draftMetadata.get(gap) ?? {}) : {},
    };
    const drafter = isPluginDraft(by) ? by : null;
    const arrived: OfferText = { value, by: drafter, meta: {} };
    const write = Symbol("outside");
    if (keepReplaced(replaced, value) && (held || !fromOutside)) {
      ui.startOfferUse(gap, field, { used: { text: arrived, draft: arrived }, replaced, write });
      kept.push(field);
    }
    // A text of the user's that is still in the field stays there, and the new one is offered beside it, as Fill's own draft is.
    const fresh = held && !held.by && held.value !== value ? draftLines({ [field]: value }, drafter, {})[field] : undefined;
    // While a text is held it can still go in, so the use stays open and the field tells.
    ui.changeOffers(gap, field, (offers) => {
      // Nothing is held: the field showed `before`, which settles a use that is still open from an earlier change.
      const settled = kept.includes(field) ? endUse(offers, write, true, value) : { lines: linesNow(offers, before) };
      const next = afterNewDraft(held ? offers : settled, fresh);
      return isUsers ? next : withNewestDraft(next, arrived);
    });
    if (!isUsers) ui.noteNewestDraft(gap, field, arrived);
    if (field === "text" && !held) ui.setDraftMeta(gap, {});
  }
  if (changed.length === 0) return;
  console.info(`fill: ${changed.join(" and ")} of a gap changed from outside the page or by a late save; ${kept.length > 0 ? `Put back is kept for ${kept.join(" and ")}` : "no text of the user was replaced"}`);
}

/**
 * Compares two versions of the project the page got one after the other, and offers what a change from outside
 * replaced. Nothing for the first version, or for two different openings: what was there before is not known.
 */
function noteOutsideTexts(was: ProjectView | null | undefined, now: ProjectView | null | undefined, seen: Seen): void {
  if (was?.opening !== now?.opening) {
    seen.outside.clear();
    seen.writes.clear();
  }
  if (!now) return;
  // First of all: the texts below go by what the page's own writes have settled.
  const written = takeNewWrites(now, seen);
  if (was?.opening === now.opening) {
    const before = promptsOf(was.project.gaps);
    const cuts = new Set(was.project.cuts.map((cut) => cut.id));
    for (const [gap, prompt] of promptsOf(now.project.gaps)) {
      const old = before.get(gap);
      // A write is looked at also when it changed no word.
      const touched = old !== prompt || PROMPT_FIELDS.some((field) => written.by.has(fieldKey(gap, field)));
      if (touched) noteGap(now, gap, old, prompt, seen, written, !old && !gapEnds(gap).every((end) => cuts.has(end)));
    }
  } else {
    for (const { after, before, field, by, revision } of now.promptWrites) {
      promptWritesOf(now.opening).noteWriter(gapKey(after, before), field, by, revision);
    }
  }
  promptWritesOf(now.opening).shown(now.revision);
}

/** Looks at every version of the project the page gets from `core`, until the returned function is called. */
export function watchOutsideTexts(queryClient: QueryClient, core: CoreKey): () => void {
  const key = keys.project(core);
  const hash = JSON.stringify(key);
  const read = () => queryClient.getQueryData<ProjectView | null>(key);
  const seen: Seen = { outside: new Set(), writes: new Map() };
  let last = read();
  noteOutsideTexts(undefined, last, seen);
  return queryClient.getQueryCache().subscribe((event) => {
    if (event.type !== "updated" || event.query.queryHash !== hash) return;
    const now = read();
    if (now === last) return;
    const was = last;
    last = now;
    noteOutsideTexts(was, now, seen);
  });
}
