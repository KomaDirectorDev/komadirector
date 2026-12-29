/**
 * The text of a field whose save is a request. The field shows what the user typed until the project on
 * screen really holds it: not only until the request goes out, or even is answered, because the saved value
 * reaches the field a moment later. Showing the old value in between would lose what is typed on top of it and
 * move the cursor to the end.
 */
import type { Scoped } from "../core/projectScope.ts";

/** What the user typed. `saved` is the project version that holds it, once the core answered. */
export interface FieldDraft<T> {
  value: T;
  saved?: Scoped;
}

/** Whether the draft still has to be saved: never sent, on its way, refused, or typed on since. */
export function isUnsaved(draft: FieldDraft<unknown> | undefined): boolean {
  return draft !== undefined && draft.saved === undefined;
}

/**
 * The typed value to show, or `undefined` to show the project's. `shown` is the project version the field is
 * drawn from. A saved draft is over once that version has it; a newer one may hold another writer's value. A
 * version of another opening counts its own revisions, so a saved draft is over there too.
 */
export function typedValue<T>(draft: FieldDraft<T> | undefined, shown: Scoped): T | undefined {
  if (!draft) return undefined;
  const { saved } = draft;
  const over = saved !== undefined && (saved.opening !== shown.opening || shown.revision >= saved.revision);
  return over ? undefined : draft.value;
}

/**
 * The draft after the core saved `sent` in version `answer`: unchanged when the user has typed another value
 * since. `same` compares two values; typing the same one again is not another value. Only for the newest
 * request of the field: with a later one on its way, that one decides what the project ends up with.
 */
export function draftSaved<T>(
  draft: FieldDraft<T> | undefined,
  sent: T,
  answer: Scoped,
  same: (a: T, b: T) => boolean = Object.is,
): FieldDraft<T> | undefined {
  if (!draft || draft.saved || !same(draft.value, sent)) return draft;
  return { value: draft.value, saved: { opening: answer.opening, revision: answer.revision } };
}

/**
 * Whether a queued save of `value` still has to be sent once earlier requests for the field have ended: true only
 * while `draft` is still that very unsaved value. A Put back, draft, or newer edit that replaced `draft` while this
 * save waited makes the queued save stale (point 26).
 */
export function stillToSave<T>(
  draft: FieldDraft<T> | undefined,
  value: T,
  same: (a: T, b: T) => boolean = Object.is,
): boolean {
  return draft !== undefined && isUnsaved(draft) && same(draft.value, value);
}
