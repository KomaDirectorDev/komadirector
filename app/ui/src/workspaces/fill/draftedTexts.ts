/**
 * What a drafted prompt may replace: only a text that is still the one its job started from. What the user
 * typed or saved meanwhile stays, and the draft is offered beside it. The prompt and the negative prompt are judged
 * apart.
 */

/** Which text: `text` is the prompt, `negative` what must not appear. Named as in the project's `Prompt`. */
export type PromptField = "text" | "negative";
/** Both texts, in the order they are shown. */
export const PROMPT_FIELDS: readonly PromptField[] = ["text", "negative"];

/** Both texts of a gap, as shown at one moment. */
export type PromptTexts = Readonly<Record<PromptField, string>>;

/** What a prompt plugin drafted: `negative` is left out when it drafted none, so the one the gap has stays. */
export type DraftedTexts = Readonly<Partial<Record<PromptField, string>>>;

/** A draft divided by whether it may replace the gap's text. */
export interface SortedDraft {
  /** Drafted texts whose field still holds what it held when the job started. */
  replace: DraftedTexts;
  /** Drafted texts whose field was changed since; the user decides about them. */
  offer: DraftedTexts;
}

/**
 * Divides `drafted` by comparing the gap's texts as the job started with the ones it has `now`. A field that already
 * holds exactly the drafted text loses nothing, so there is nothing to offer for it.
 */
export function sortDraft(drafted: DraftedTexts, started: PromptTexts, now: PromptTexts): SortedDraft {
  const replace: Partial<Record<PromptField, string>> = {};
  const offer: Partial<Record<PromptField, string>> = {};
  for (const field of PROMPT_FIELDS) {
    const value = drafted[field];
    if (value === undefined) continue;
    const changed = now[field] !== started[field] && now[field] !== value;
    (changed ? offer : replace)[field] = value;
  }
  return { replace, offer };
}

/** What the user did in the fields between a write and its answer. */
export interface TypedSince {
  /** Fields the user typed in, also when they hold the same text again. */
  typed: ReadonlySet<PromptField>;
  /** Fields that held the written text as the user typed in them, or came to hold it. */
  seen: ReadonlySet<PromptField>;
}

/** What the answer to a write may do. */
export interface AnsweredDraft extends SortedDraft {
  /** Texts that went in and that the user typed on before the answer: in neither other part. */
  typedOn: readonly PromptField[];
}

/**
 * Divides the texts that were `written` over `before` once the core answered, by the ones the gap has `now`. A field
 * the user typed in since the write is left alone, also when it holds the text of `before` again: typing said that this
 * text is the user's. The written text is then offered, unless the user had it in the field already.
 */
export function sortAnswered(written: DraftedTexts, before: PromptTexts, now: PromptTexts, { typed, seen }: TypedSince): AnsweredDraft {
  const { replace, offer } = sortDraft(written, before, now);
  const left = PROMPT_FIELDS.filter((field) => offer[field] !== undefined || (replace[field] !== undefined && typed.has(field) && now[field] !== written[field]));
  const only = (keep: (field: PromptField) => boolean): DraftedTexts =>
    Object.fromEntries(PROMPT_FIELDS.filter((field) => written[field] !== undefined && keep(field)).map((field) => [field, written[field]]));
  return {
    replace: only((field) => !left.includes(field)),
    offer: only((field) => left.includes(field) && !seen.has(field)),
    typedOn: left.filter((field) => seen.has(field)),
  };
}

/** Whether `drafted` holds any text. */
export const hasTexts = (drafted: DraftedTexts): boolean => PROMPT_FIELDS.some((field) => drafted[field] !== undefined);

/** What a prompt plugin says about its draft, shown above the prompt. */
export interface DraftMeta {
  category?: string;
  style?: string;
  similarity?: number;
}

/** A text that a button can put in a field. */
export interface OfferText {
  value: string;
  /** Who wrote it, as in the project's `Prompt.by`: a plugin, or null for the user. */
  by: string | null;
  meta: DraftMeta;
}

/**
 * What one line beside a field offers: the draft (or a text saved from outside, `outsideTexts.ts`) that did not go in, or, once a button was pressed, the text that it
 * replaced. `draft` is kept with both, to tell which of the two it is and to offer the draft again.
 */
export interface FieldOffer {
  text: OfferText;
  draft: OfferText;
}

/** A button's text on its way into the project: it is not known yet whether it went in. */
export interface PendingUse {
  /** The line whose button was pressed. */
  used: FieldOffer;
  /** What the field held right before the write. */
  replaced: OfferText;
  /** Names this write, so that its answer ends no other one. */
  write: symbol;
  /**
   * The newest text that arrived from outside while this use was under way, so a replaced text settled over it knows
   * it as another text (`Use this text`), not as the user's (`Put back`) (point 22).
   */
  outside?: OfferText;
}

/**
 * What is offered beside one field. A press is noted right before its write, not with the answer, so the replaced text
 * can be put back however the answer comes, or when it never does. Until then the field tells: while it holds the
 * replaced text, the text did not go in as far as the user can see.
 */
export interface FieldOffers {
  /** The lines; without what `use` changes in them. No two offer the same text. */
  lines: readonly FieldOffer[];
  use?: PendingUse;
}

/** The offers of one gap. */
export type GapOffers = Readonly<Partial<Record<PromptField, FieldOffers>>>;

/** The line for each drafted text that did not go in. */
export function draftLines(drafted: DraftedTexts, by: string | null, meta: DraftMeta): Readonly<Partial<Record<PromptField, FieldOffer>>> {
  return Object.fromEntries(PROMPT_FIELDS.flatMap((field) => {
    const value = drafted[field];
    if (!value) return [];
    const draft: OfferText = { value, by, meta };
    return [[field, { text: draft, draft }]];
  }));
}

/** Whether the line offers the draft, not a text that was replaced. */
export const offersDraft = ({ text, draft }: FieldOffer): boolean => text.value === draft.value;

/** Prefix of `Prompt.by` for prompts imported from an in-between plan: no job of the app keeps them. */
const IMPORTED_PROMPT_PREFIX = "inbetween_plan:";

/** Whether `by` (`Prompt.by`) names a prompt plugin whose finished job keeps the text: not the user, nobody known or an imported plan. */
export const isPluginDraft = (by: string | null): by is string => !!by && !by.startsWith(IMPORTED_PROMPT_PREFIX);

/**
 * Whether a text that a finished draft replaces on its own must be offered with **Put back**: true when the
 * field held non-empty text written by the user, imported from an in-between plan (`inbetween_plan:`), or whose writer
 * is unknown (`by` is null or empty), and the draft changes it; false for an empty field, an unchanged earlier draft of
 * a prompt plugin (`by` names a plugin), or the same text.
 */
export const keepReplaced = (replaced: OfferText, next: string): boolean =>
  replaced.value !== "" && replaced.value !== next && !isPluginDraft(replaced.by);

const without = (lines: readonly FieldOffer[], value: string) => lines.filter(({ text }) => text.value !== value);

/**
 * The line after its text went in over `replaced`, which it offers now. Over an empty field there is nothing to bring
 * back: a used draft leaves no line, and a text put back offers the draft again, unless that was an emptied field.
 * An unchanged draft of a plugin is offered as such, also when it is not the one that `used` came with.
 */
export function afterUse(used: FieldOffer, replaced: OfferText): FieldOffer | undefined {
  const { draft } = used;
  if (replaced.value !== "" && replaced.value !== draft.value && isPluginDraft(replaced.by)) return { text: replaced, draft: replaced };
  if (replaced.value !== "") return { text: replaced.value === draft.value ? draft : replaced, draft };
  return offersDraft(used) || draft.value === "" ? undefined : { text: draft, draft };
}

/** The line that offers `value` as a replaced text. */
const usersLine = (lines: readonly FieldOffer[], value: string) => lines.find((line) => !offersDraft(line) && line.text.value === value);

/**
 * The lines as the field shows `shown`. A use under way counts once the field left the text it replaces: the replaced
 * text takes the place of the used one, or the first place if that line is gone. But a field that holds a third text
 * is no proof that the used one went in, so the line of a used text that was itself replaced stays: it can be the only
 * copy. A used draft goes, its job keeps it. A line of the user's with the same words as either of the two stays as it
 * is: only Put back or Dismiss of that very line ends it, never somebody else who writes the same words.
 */
export function linesNow({ lines, use }: FieldOffers, shown: string): readonly FieldOffer[] {
  if (!use || shown === use.replaced.value) return lines;
  const { used, replaced, outside } = use;
  const raw = afterUse(used, replaced);
  const line = (raw && usersLine(lines, raw.text.value)) ?? (raw && outside && shown !== used.text.value && !offersDraft(raw) ? { ...raw, draft: outside } : raw);
  const at = lines.findIndex(({ text }) => text.value === used.text.value);
  const stays = offersDraft(used) ? usersLine(lines, used.text.value) : at >= 0 && shown !== used.text.value ? used : undefined;
  const swap = (part: readonly FieldOffer[]) => without(line ? without(part, line.text.value) : part, used.text.value);
  return [...swap(lines.slice(0, Math.max(0, at))), ...(line ? [line] : []), ...(stays ? [stays] : []), ...swap(lines.slice(Math.max(0, at)))];
}

/** The offers as the text of `use.used` is about to be written over `use.replaced`. */
export const startUse = (offers: FieldOffers, use: PendingUse): FieldOffers => ({ lines: linesNow(offers, use.replaced.value), use });

/**
 * The offers once the core answered `write` and the field shows `shown`: `wentIn` is false when it refused.
 * A refusal whose field still holds what `use` would have replaced restores `offers.lines`; if something else replaced
 * that text meanwhile (`shown !== replaced.value`), `linesNow` keeps the replaced text so its only copy is not dropped
 * (point 22). Unchanged when something ended that use before.
 */
export function endUse(offers: FieldOffers, write: symbol, wentIn: boolean, shown: string): FieldOffers {
  if (offers.use?.write !== write) return offers;
  const { replaced, outside } = offers.use;
  // The workspace is drawn a moment after the project changed: a noted outside text is newer than `shown` (point 22).
  const now = !wentIn && outside && shown === replaced.value ? outside.value : shown;
  return { lines: wentIn || now !== replaced.value ? linesNow(offers, now) : offers.lines };
}

/**
 * The offers as the user types `value` where the field held `shown`. A replaced text that is still in the field is
 * written over, so a use under way brings it back no more. A draft the user typed the same is not offered again.
 */
export function afterTyping(offers: FieldOffers, shown: string, value: string): FieldOffers {
  if (value === shown) return offers;
  return { lines: linesNow(offers, shown).filter((line) => !offersDraft(line) || (line.text.value !== value && line.text.value !== shown)) };
}

/**
 * The offers without `target`, dismissed as the field shows `shown`. Matches both the text and whether the line offered
 * a draft or a replaced text, so a dismiss for a line that changed removes nothing. A use under way goes on.
 */
export function dismissLine(offers: FieldOffers, shown: string, target: FieldOffer): FieldOffers {
  const isDraft = offersDraft(target);
  const current = linesNow(offers, shown);
  const next = current.filter((line) => line.text.value !== target.text.value || offersDraft(line) !== isDraft);
  if (next.length === current.length) return offers;
  const pending = offers.use && shown === offers.use.replaced.value ? { use: offers.use } : {};
  return { lines: next, ...pending };
}

/**
 * A replaced text that was dismissed: it can be the only copy of what the user typed, so one press never throws
 * it away. In its place **Undo** is offered until the gap or Fill is left or the project is switched. Kept in memory
 * only. A dismissed draft needs none: its finished job keeps it.
 */
export interface DismissedText {
  gap: string;
  field: PromptField;
  line: FieldOffer;
  /** The texts of the lines below it, dismissed ones too, to find its place again when lines come and go. */
  below: readonly string[];
}

/** Where among `lines` the dismissed text belongs: above the first line that was below it. */
export function undoPlace({ below }: DismissedText, lines: readonly FieldOffer[]): number {
  const at = lines.findIndex(({ text }) => below.includes(text.value));
  return at < 0 ? lines.length : at;
}

/** Whether **Undo** has something to bring back: not a text that the field holds or that `lines` offer as a replaced one. */
export const canUndo = ({ line }: DismissedText, lines: readonly FieldOffer[], shown: string): boolean =>
  line.text.value !== shown && !lines.some((other) => !offersDraft(other) && other.text.value === line.text.value);

/** One row beside a field: a line that is offered, or, with `undo`, the place of a dismissed one. */
export interface OfferRow {
  line: FieldOffer;
  undo?: DismissedText;
}

/** `lines` with the dismissed texts of the field, newest first, in their places; one that is offered again has no row. */
export function offerRows(lines: readonly FieldOffer[], dismissed: readonly DismissedText[]): readonly OfferRow[] {
  const rows: OfferRow[] = lines.map((line) => ({ line }));
  for (const undo of dismissed) {
    const { line } = undo;
    if (lines.some((other) => !offersDraft(other) && other.text.value === line.text.value)) continue;
    rows.splice(undoPlace(undo, rows.map((row) => row.line)), 0, { line, undo });
  }
  return rows;
}

/** The dismissed texts of one field. */
export const dismissedIn = (all: readonly DismissedText[], gap: string, field: PromptField): readonly DismissedText[] =>
  all.filter((one) => one.gap === gap && one.field === field);

/**
 * All dismissed texts, newest first, once `target` was dismissed from `offers`: a text is in them once per field.
 * Unchanged for a draft.
 */
export function withDismissed(
  all: readonly DismissedText[], gap: string, field: PromptField, offers: FieldOffers, shown: string, target: FieldOffer,
): readonly DismissedText[] {
  if (offersDraft(target)) return all;
  const { value } = target.text;
  const values = offerRows(linesNow(offers, shown), dismissedIn(all, gap, field)).map(({ line }) => line.text.value);
  const others = all.filter((one) => one.gap !== gap || one.field !== field || one.line.text.value !== value);
  return [{ gap, field, line: target, below: values.slice(values.indexOf(value) + 1) }, ...others];
}

/**
 * The dismissed texts as `use` starts: the text that takes the place of the used one is below the same ones, so no line
 * moves. The used one stays below them too, because the core can refuse the use.
 */
export function belowAfterUse(all: readonly DismissedText[], gap: string, field: PromptField, { used, replaced }: PendingUse): readonly DismissedText[] {
  const offered = afterUse(used, replaced)?.text.value;
  if (offered === undefined) return all;
  return all.map((one) => one.gap === gap && one.field === field && one.below.includes(used.text.value) && !one.below.includes(offered)
    ? { ...one, below: [...one.below, offered] } : one);
}

/** The offers with the dismissed text back in its place. Unchanged when there is nothing to bring back. */
export function undoDismiss(offers: FieldOffers, shown: string, dismissed: DismissedText): FieldOffers {
  const current = linesNow(offers, shown);
  if (!canUndo(dismissed, current, shown)) return offers;
  const others = without(current, dismissed.line.text.value);
  const at = undoPlace(dismissed, others);
  const pending = offers.use && shown === offers.use.replaced.value ? { use: offers.use } : {};
  return { lines: [...others.slice(0, at), dismissed.line, ...others.slice(at)], ...pending };
}

/**
 * The offers once a new draft ended, with the line `fresh` if it did not go in. An old draft goes, its job keeps it;
 * a replaced text stays, because that line can be the only copy of what the user typed. An open Put back over an old
 * draft also ends, so the old draft does not show again with an untrue line; one over user-edited text stays.
 */
export function afterNewDraft(offers: FieldOffers, fresh: FieldOffer | undefined): FieldOffers {
  const replaced = offers.lines.filter((line) => !offersDraft(line));
  const dropPendingOldDraft = offers.use !== undefined
    && !offersDraft(offers.use.used)
    && (offers.use.replaced.value === offers.use.used.draft.value
      || offers.use.replaced.value === ""
      || offers.use.replaced.by !== null);
  const pending = offers.use && !dropPendingOldDraft ? { use: offers.use } : {};
  // The same words that are offered as a replaced text already stay that one.
  return { ...pending, lines: fresh && !usersLine(replaced, fresh.text.value) ? [fresh, ...replaced] : replaced };
}

/**
 * The offers with `draft` as what each replaced text was replaced by, once it came from outside: Put back of any of
 * them then offers that newest text as another one, not as a replaced text of the user's. Unchanged when one of the lines
 * or a pending use holds that very text as the user's: as a draft the next new text would end it.
 */
export function withNewestDraft(offers: FieldOffers, draft: OfferText): FieldOffers {
  if (offers.lines.some((line) => !offersDraft(line) && line.text.value === draft.value)) return offers;
  if (offers.use && ((!offersDraft(offers.use.used) && offers.use.used.text.value === draft.value) || offers.use.replaced.value === draft.value)) {
    return offers;
  }
  const use = offers.use && (offersDraft(offers.use.used)
    ? { ...offers.use, outside: draft }
    : { ...offers.use, used: { ...offers.use.used, draft } });
  return { ...offers, ...(use && { use }), lines: offers.lines.map((line) => (offersDraft(line) ? line : { ...line, draft })) };
}

/** `withNewestDraft` for the dismissed texts of a field, so that one brought back knows the newest text from outside too. */
export function dismissedWithNewestDraft(
  all: readonly DismissedText[], gap: string, field: PromptField, draft: OfferText,
): readonly DismissedText[] {
  const own = dismissedIn(all, gap, field);
  if (own.length === 0 || own.some(({ line }) => line.text.value === draft.value)) return all;
  return all.map((one) => (own.includes(one) ? { ...one, line: { ...one.line, draft } } : one));
}

/** The offers by gap key with those of the gap's `field` changed; a gap with none is left out. */
export function withOffers(
  all: ReadonlyMap<string, GapOffers>, gap: string, field: PromptField, change: (offers: FieldOffers) => FieldOffers,
): ReadonlyMap<string, GapOffers> {
  const before = all.get(gap)?.[field] ?? { lines: [] };
  const after = change(before);
  if (after === before) return all;
  const others = Object.fromEntries(Object.entries(all.get(gap) ?? {}).filter(([key]) => key !== field));
  const offers: GapOffers = after.lines.length > 0 || after.use ? { ...others, [field]: after } : others;
  const next = new Map(all);
  if (Object.keys(offers).length > 0) next.set(gap, offers);
  else next.delete(gap);
  return next;
}
