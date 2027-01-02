/**
 * What the user changed in the intent of a gap and has not saved yet, field by field. A field that is not in here
 * shows what is saved, also when the assistant or a job changes it, and a save leaves it as it is saved. A changed field
 * belongs to the saved value it was typed over. Once the project holds another one, saved by something else, the text
 * stays, but it is not saved until the user chooses, as for key offsets (`keyOffsets.ts`): keep it, now over the new
 * value, or take the saved one. The steps are one field. The text of a saved field stays on screen as it was typed: what is
 * stored is trimmed, but the user can be about to type on after a space or a line break.
 */
import type { Schema } from "@komadirector/core-client";
import { type Gap, type GapPositions, type IntentDraft, writeIntent } from "./model.ts";

/** One part of an intent that is changed, asked about and saved on its own. */
export type IntentField = keyof IntentDraft;

/** The fields in the order the card shows them. */
export const INTENT_FIELDS = ["description", "steps", "camera", "keep", "avoid"] as const satisfies readonly IntentField[];

/** What the user is told a field is. */
export const INTENT_FIELD_NAMES: Readonly<Record<IntentField, string>> = {
  description: "description", steps: "steps", camera: "camera", keep: "Keep list", avoid: "Avoid list",
};

/** A value of any field. */
type Value = IntentDraft[IntentField];

/** A field the user changed. */
export interface EditedField {
  value: Value;
  /** The saved value it changes. */
  on: Value;
  /**
   * What a save of the user sent for the field. Until that is `over`, a new saved value can be its own, so nothing is
   * asked. A save that failed can still have reached the core: the value it sent is never one from elsewhere. `before` is
   * what a failed save had sent earlier, for when the core refuses this one. `dropEmpty` is set only for Save intent so
   * Generate/Evaluate/Batch never remove an empty step row while it may be in focus.
   */
  sent?: { value: Value; over?: true; before?: EditedField["sent"]; dropEmpty?: true };
  /**
   * The click (`IntentClick.number`) of the last save of the field that waits for its turn. Until that goes out, the field
   * is a change whatever it holds: also when it is put back to the saved value, because the save will replace that.
   */
  queued?: number;
  /**
   * The clicks (`IntentClick.number`) of Generate, Evaluate and batches that have not come to their save of the field yet:
   * they wait for a check, the prompt or an earlier gap. Until then the field is a change whatever it holds, as for `queued`.
   * Several can wait at once, and one that ends without a save takes back only its own.
   */
  clicks?: readonly number[];
  /** The saved value is another one than `on` now, and the user has not chosen between the two yet. */
  savedChanged?: true;
  /** The project holds `value` but for what a save trims: no change, only the text on screen, until it is typed on. */
  stored?: true;
}

/** The changed fields of one gap. */
export type IntentEdit = Readonly<Partial<Record<IntentField, EditedField>>>;

/** The changed fields by gap key; a gap without any is not in it. */
export type IntentEdits = Readonly<Record<string, IntentEdit>>;

const NOTHING: IntentDraft = { description: "", camera: "", keep: "", avoid: "", steps: [] };

const entriesOf = (edit: IntentEdit): [IntentField, EditedField][] =>
  INTENT_FIELDS.flatMap((field) => (edit[field] ? [[field, edit[field]] as [IntentField, EditedField]] : []));

/** The fields of `edit` that are not saved, without those only kept as they were typed. */
export const unsavedFields = (edit: IntentEdit): IntentEdit =>
  Object.fromEntries(entriesOf(edit).filter(([, { stored, clicks }]) => !stored || clicks));

/** Whether two values are the same to the user: exactly, spaces and empty steps included. */
const identical = (a: Value, b: Value): boolean => a === b || JSON.stringify(a) === JSON.stringify(b);

/** Whether two values of `field` are saved as the same. */
export function savedAsSame(field: IntentField, a: Value, b: Value, positions: GapPositions): boolean {
  const written = (value: Value) => JSON.stringify(writeIntent({ ...NOTHING, [field]: value }, positions));
  return identical(a, b) || written(a) === written(b);
}

/** The intent on screen: what is `saved`, with the user's changes. */
export const shownIntent = (saved: IntentDraft, edit: IntentEdit | undefined): IntentDraft =>
  ({ ...saved, ...Object.fromEntries(entriesOf(edit ?? {}).map(([field, { value }]) => [field, value])) });

/** `field` now that the project holds `saved` for it: itself, marked for the user's choice, or null when it is no change any more. */
function overSaved(field: IntentField, edited: EditedField, saved: Value, positions: GapPositions): EditedField | null {
  if (edited.queued !== undefined) return edited; // nothing is over or asked before that save had its turn
  const { clicks, ...change } = edited;
  if (!clicks) return changeOver(field, edited, saved, positions);
  // The user is asked as ever, but the field stays: an action is still to save what it held at the click. One that is no
  // change by itself shows what is saved.
  const live = { ...(changeOver(field, change, saved, positions) ?? { value: saved, on: saved }), clicks };
  return JSON.stringify(live) === JSON.stringify({ ...change, clicks }) ? edited : live;
}

/** Drops empty step rows (which `writeIntent` omits on save) while keeping trailing spaces on non-empty steps. */
const nonEmptySteps = (value: Value): Value =>
  Array.isArray(value) ? value.filter((step) => step.text.trim() !== "") : value;

/** `overSaved` for a field that no save waits for. */
function changeOver(field: IntentField, edited: EditedField, saved: Value, positions: GapPositions): EditedField | null {
  const { value, on, sent, stored } = edited;
  const same = (a: Value, b: Value) => savedAsSame(field, a, b, positions);
  if (stored) return same(value, saved) && !identical(value, saved) ? edited : null;
  if (sent && same(saved, sent.value)) {
    const kept = field === "steps" && sent.dropEmpty && identical(value, sent.value) ? nonEmptySteps(value) : value;
    if (identical(kept, saved)) return null;
    return { value: kept, on: saved, ...(identical(value, sent.value) && { stored: true as const }) };
  }
  if (sent && !sent.over) return edited;
  if (same(saved, on)) {
    if (identical(value, saved)) return null; // typed back
    // Typed back to the text a save left on screen. Not after a failed save, which can still have reached the core.
    if (identical(value, on) && !sent) return { value, on, stored: true };
    // The saved one can be back to what it was typed over: there is nothing to choose any more.
    return edited.savedChanged ? { value, on, ...(sent && { sent }) } : edited;
  }
  if (same(value, saved)) return null; // the project holds what was typed
  // Put back while a save waited, then saved elsewhere: no change of the user's, so nothing to ask.
  if (identical(value, on) && !sent && !edited.savedChanged) return null;
  return edited.savedChanged ? edited : { value, on, ...(sent && { sent }), savedChanged: true };
}

/** The changes of one gap over its `saved` intent; `edit` itself when nothing changes. */
export function liveIntent(edit: IntentEdit, saved: IntentDraft, positions: GapPositions): IntentEdit {
  const before = entriesOf(edit);
  const now = before.flatMap(([field, edited]) => {
    const live = overSaved(field, edited, saved[field], positions);
    return live ? [[field, live] as const] : [];
  });
  return now.length === before.length && now.every(([, live], i) => live === before[i]![1]) ? edit : Object.fromEntries(now);
}

/** `edits` with `edit` for the gap `key`. */
export function withEdit(edits: IntentEdits, key: string, edit: IntentEdit): IntentEdits {
  const others = Object.fromEntries(Object.entries(edits).filter(([other]) => other !== key));
  return entriesOf(edit).length > 0 ? { ...others, [key]: edit } : others;
}

/**
 * `edit` once the user changed the fields of `patch`, over what is `saved` unless they were changed already. One that was
 * `stored` is changed over its text on screen, so that typing back to that is no change.
 */
export function typeIntent(edit: IntentEdit, saved: IntentDraft, patch: Partial<IntentDraft>): IntentEdit {
  const typed = INTENT_FIELDS.flatMap((field) => {
    const value = patch[field];
    const before = edit[field]?.stored ? { on: edit[field].value, ...waiting(edit[field]) } : edit[field];
    return value === undefined ? [] : [[field, { on: saved[field], ...before, value }] as const];
  });
  return { ...edit, ...Object.fromEntries(typed) };
}

/** The fields the user has to choose for. */
export const askedFields = (edit: IntentEdit): IntentField[] =>
  entriesOf(edit).flatMap(([field, { savedChanged }]) => (savedChanged ? [field] : []));

/** `edit` once the user keeps their `field` over the one saved now. It is not saved by that. */
export function keepField(edit: IntentEdit, field: IntentField, saved: IntentDraft): IntentEdit {
  const kept = edit[field];
  return kept ? { ...edit, [field]: { value: kept.value, on: saved[field], ...waiting(kept) } } : edit;
}

/** `edit` without `field`: the saved one shows. */
export const takeSavedField = (edit: IntentEdit, field: IntentField): IntentEdit =>
  Object.fromEntries(entriesOf(edit).filter(([other]) => other !== field));

/** What the user's saves wrote last for each field of a gap, and the count of saves (`landed`) that was. */
export type OwnSaves = Readonly<Partial<Record<IntentField, { value: Value; landed: number }>>>;

/** `own` once a save of `values` landed. Only what was sent: another field on the page can be from elsewhere. */
export const withOwnSave = (own: OwnSaves, values: Partial<IntentDraft>, landed: number): OwnSaves =>
  ({ ...own, ...Object.fromEntries(Object.entries(values).map(([field, value]) => [field, { value, landed }])) });

/** The values of `own` that landed after the count was `landed`. */
export const ownSince = (own: OwnSaves, landed: number): Partial<IntentDraft> =>
  Object.fromEntries(Object.entries(own).flatMap(([field, one]) => (one.landed > landed ? [[field, one.value]] : [])));

/** The fields of a save of `edit`, as it was at the click, that may go over the project's intent. */
export interface FieldsToSave {
  values: Partial<IntentDraft>;
  /** The fields left out: something else saved another value meanwhile, and the user has not chosen. */
  left: IntentField[];
}

/**
 * What a save may write over `saved`, the newest intent the page has. `own` is what earlier saves of the user wrote
 * since the click (`ownSince`): that is no value from elsewhere, and neither is one that a save without an answer had sent.
 */
export function fieldsToSave(edit: IntentEdit, saved: IntentDraft, own: Partial<IntentDraft>, positions: GapPositions): FieldsToSave {
  const may = ([field, { on, value, sent }]: [IntentField, EditedField]) =>
    [on, value, ...(sent ? [sent.value] : []), ...(own[field] === undefined ? [] : [own[field]])].some((known) => savedAsSame(field, saved[field], known, positions));
  const all = entriesOf(edit);
  return {
    values: Object.fromEntries(all.filter(may).map(([field, { value }]) => [field, value])),
    left: all.filter((one) => !may(one)).map(([field]) => field),
  };
}

/**
 * The core's request: only the fields of `values`, each with what the page read for it in `gap`, exactly as it is
 * saved. The core keeps the other fields, and writes nothing when one of these holds another value by now.
 */
export function intentRequest(gap: Gap | null, values: Partial<IntentDraft>, positions: GapPositions): Schema<"GapIntentRequest"> {
  const written = writeIntent({ ...NOTHING, ...values }, positions);
  const { description = "", steps = [], camera = "", keep = [], avoid = [] } = gap?.intent ?? {};
  /** The fields of `values`, out of a whole intent; the steps go with their key links. */
  const only = (intent: Schema<"Intent">, keyIds: (string | null)[]): Schema<"GapIntentFields"> => ({
    ...Object.fromEntries(INTENT_FIELDS.flatMap((field) => (values[field] === undefined ? [] : [[field, intent[field]]]))),
    ...(values.steps !== undefined && { keyIds }),
  });
  return {
    changes: only(written.intent, written.keyIds),
    was: only({ description, steps, camera, keep, avoid }, gap?.intentKeyIds ?? []),
  };
}

/** The marks of the saves that still wait, for a field that is changed otherwise. */
const waiting = ({ queued, clicks }: EditedField): Pick<EditedField, "queued" | "clicks"> =>
  ({ ...(queued !== undefined && { queued }), ...(clicks && { clicks }) });

/** `edited` with only those of its `clicks` that `stays` keeps. */
function withClicks({ clicks = [], ...rest }: EditedField, stays: (click: number) => boolean): EditedField {
  const left = clicks.filter(stays);
  return left.length > 0 ? { ...rest, clicks: left } : rest;
}

/** `edit` once the user clicked, at `click`, an action that saves `values` after a while (`EditedField.clicks`). */
export const intentClicked = (edit: IntentEdit, saved: IntentDraft, values: Partial<IntentDraft>, click: number): IntentEdit =>
  mapSent(reopened(edit, saved, values), values, (edited) => ({ ...edited, clicks: [...(edited.clicks ?? []).filter((other) => other !== click), click] }));

/** `edit` once the action of that click is to save nothing of it any more, or its save has the mark from now on. */
export const intentReleased = (edit: IntentEdit, click: number): IntentEdit =>
  Object.fromEntries(entriesOf(edit).map(([field, edited]) => [field, withClicks(edited, (other) => other !== click)]));

/**
 * `edit` with every field of `values` as a change. One the user put back to the saved value since the click is none any
 * more: it becomes one again, with its text on screen, because the save of `values` is about to replace that. A `stored`
 * one keeps its marks and is changed over that text, as in `typeIntent`: without the save it is `stored` again.
 */
function reopened(edit: IntentEdit, saved: IntentDraft, values: Partial<IntentDraft>): IntentEdit {
  const undone = INTENT_FIELDS.flatMap((field): [IntentField, EditedField][] => {
    const now = edit[field];
    if (values[field] === undefined || (now && !now.stored)) return [];
    return [[field, now ? { value: now.value, on: now.value, ...waiting(now) } : { value: saved[field], on: saved[field] }]];
  });
  return { ...edit, ...Object.fromEntries(undone) };
}

/** `edit` once the save of `values` asked for at the click numbered `click` waits for its turn (`EditedField.queued`). */
export const intentQueued = (edit: IntentEdit, saved: IntentDraft, values: Partial<IntentDraft>, click: number): IntentEdit =>
  mapSent(reopened(intentReleased(edit, click), saved, values), values, (edited) => ({ ...edited, queued: click }));

/** `edit` once the save of that click waits no longer, sent or not. A later one of the same field still can. */
export const intentTurn = (edit: IntentEdit, click: number): IntentEdit =>
  Object.fromEntries(entriesOf(edit).map(([field, { queued, ...rest }]) => [field, queued === undefined || queued === click ? rest : { ...rest, queued }]));

/** `edit` as a save of `values` goes out over `saved`. `dropEmpty` is true only for Save intent. */
export function intentSent(edit: IntentEdit, saved: IntentDraft, values: Partial<IntentDraft>, dropEmpty = false): IntentEdit {
  return mapSent(
    reopened(edit, saved, values),
    values,
    (edited, value) => ({ ...edited, sent: { value, ...(edited.sent && { before: edited.sent }), ...(dropEmpty && { dropEmpty: true as const }) } }),
  );
}

/** `edit` after that save failed: the changes stay. */
export const intentNotSaved = (edit: IntentEdit, values: Partial<IntentDraft>): IntentEdit =>
  mapSent(edit, values, (edited, value) => ({ ...edited, sent: { value, over: true } }));

/**
 * `edit` after the core refused that save, because a field of it was saved elsewhere meanwhile: nothing of it was written
 *. A field that the user had put back to the saved value is no change again, only its text as it was typed (`stored`).
 */
export const intentRefused = (edit: IntentEdit, values: Partial<IntentDraft>, positions: GapPositions): IntentEdit =>
  Object.fromEntries(entriesOf(edit).flatMap(([field, edited]) => {
    if (values[field] === undefined) return [[field, edited]];
    const { sent, ...change } = edited;
    if (sent?.before) return [[field, { ...change, sent: sent.before }]];
    return change.queued === undefined && !change.clicks && savedAsSame(field, change.value, change.on, positions)
      ? [[field, { value: change.value, on: change.on, stored: true as const }]] : [[field, change]];
  }));

/**
 * `edit` once the core saved `values`, asked for at `click`: what was typed since stays, now over the saved ones. The rest
 * is `stored`. A field whose `sent` was already cleared (because its event landed and the user later edited on top of a
 * newer saved value) keeps its own `on`. An older click writes nothing of the gap any more (`IntentOrder.newerSaved`), so
 * none of its marks stay.
 */
export const intentSaved = (edit: IntentEdit, values: Partial<IntentDraft>, click: number): IntentEdit =>
  Object.fromEntries(entriesOf(edit).map(([field, edited]) => {
    const trimmed = withClicks(edited, (other) => other > click);
    const value = values[field];
    if (value === undefined || !trimmed.sent) return [field, trimmed];
    const sameAsSent = identical(trimmed.value, value);
    const kept = field === "steps" && trimmed.sent.dropEmpty && sameAsSent ? nonEmptySteps(trimmed.value) : trimmed.value;
    return [field, {
      value: kept,
      on: sameAsSent ? kept : value,
      ...waiting(trimmed),
      ...(trimmed.queued === undefined && sameAsSent && { stored: true as const }),
    }];
  }));

/** `edit` with each field that is in `values` changed by `change`. */
function mapSent(edit: IntentEdit, values: Partial<IntentDraft>, change: (edited: EditedField, value: Value) => EditedField): IntentEdit {
  return Object.fromEntries(entriesOf(edit).map(([field, edited]) => {
    const value = values[field];
    return [field, value === undefined ? edited : change(edited, value)];
  }));
}

/** The saved value of `field` in one line, for the question about it. */
export function savedFieldText(field: IntentField, saved: IntentDraft): string {
  const text = field === "steps"
    ? saved.steps.map((step) => `${step.text} (${step.keyId ?? `${Math.round(step.at * 100)}%`})`).join(", ")
    : saved[field].split("\n").map((line) => line.trim()).filter(Boolean).join(field === "description" ? " " : ", ");
  return text || "empty";
}
