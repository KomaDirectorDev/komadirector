/**
 * Key offsets typed in Fill and not applied yet: one per key, so typing one leaves the others alone. An offset
 * belongs to the saved offset it was typed over. Once the project holds another one, saved by the assistant or a job,
 * the text stays but cannot be moved until the user chooses: keep it, now over the new offset, or take the
 * saved one. So nothing typed is lost, and no old number goes over a newer one by itself. Another key's Move changes only
 * the range an offset must fit, not the saved offset it was typed over: the text stays and is checked again.
 */

/** An offset typed for one key. */
export interface TypedOffset {
  text: string;
  /** The saved offset it changes. */
  on: number;
  /** The first project version that has `on`, when the page may not show it yet: after a Move of the same key. */
  since?: number;
  /** What a Move of the key sent whose answer was an error: the core can have saved it all the same. */
  sent?: number;
  /** The saved offset is another one than `on` now, and the user has not chosen between the two yet. */
  savedChanged?: true;
}

/** The typed offsets by key ID. */
export type TypedOffsets = Readonly<Record<string, TypedOffset>>;

/** A move of a key that the core has not answered. */
export interface KeyMove {
  keyId: string;
  /** The saved offset when it was sent. */
  from: number;
  to: number;
}

/** What is needed of a key here. */
type SavedKey = { id: string; timeFrames: number };

/** Whether `typed` was there for the key's saved offset when `move` was sent, or typed since on the same one. */
const isOfMove = (keyId: string, typed: TypedOffset, move: KeyMove | null): move is KeyMove =>
  move !== null && move.keyId === keyId && typed.on === move.from;

/** Whether `text` is the number `frames`. */
const says = (text: string, frames: number): boolean => text.trim() !== "" && Number(text) === frames;

/**
 * Whether the conflict banner for `offset` should be shown over `saved`: `saved` differs from what the user typed over
 * (`savedChanged`), and the field does not currently say `saved`. Reaching equality by typing only hides the banner;
 * `savedChanged` stays until the user chooses or `saved` returns to `on`.
 */
export function offsetConflictShown(offset: TypedOffset | undefined, saved: number): boolean {
  return offset?.savedChanged === true && !says(offset.text, saved);
}

/** `offset` now that the project holds `saved` for its key: itself, marked for the user's choice, or null when there is nothing to choose. */
function overSaved(offset: TypedOffset, saved: number): TypedOffset | null {
  if (offset.sent === saved) {
    // The user's own Move whose answer was lost landed: advance `on` without asking.
    if (says(offset.text, saved)) return null;
    return { text: offset.text, on: saved };
  }
  if (saved === offset.on) {
    // The saved one is back to what it was typed over: there is nothing to choose any more.
    return offset.savedChanged
      ? { text: offset.text, on: offset.on, ...(offset.sent !== undefined && { sent: offset.sent }) }
      : offset;
  }
  if (offset.savedChanged) return offset;
  // Typed back to what it was: no edit (a lost Move that landed is handled above).
  if (offset.text === String(offset.on)) return null;
  return { text: offset.text, on: offset.on, savedChanged: true };
}

/**
 * The typed offsets over what the project (`keys`, in version `revision`) holds; `typed` itself when nothing changes.
 * One whose key is gone, or whose lost Move landed with no further typing, is left out; one whose key was moved
 * elsewhere is marked `savedChanged` (also when the typed text temporarily equals `saved`, so typing through `saved`
 * never dismisses the choice or lets a later change overwrite it). The offset a `move` is under way for waits for its
 * answer, even if the key disappears meanwhile.
 */
export function liveOffsets(typed: TypedOffsets, keys: readonly SavedKey[], revision: number, move: KeyMove | null): TypedOffsets {
  const live: Record<string, TypedOffset> = {};
  for (const [id, offset] of Object.entries(typed)) {
    if (isOfMove(id, offset, move)) {
      live[id] = offset;
      continue;
    }
    const saved = keys.find((key) => key.id === id)?.timeFrames;
    if (saved === undefined) continue; // the key is gone
    const notShownYet = offset.since !== undefined && revision < offset.since;
    const now = notShownYet ? offset : overSaved(offset, saved);
    if (now) live[id] = now;
  }
  const same = Object.entries(typed).every(([id, offset]) => live[id] === offset);
  return same ? typed : live;
}

/** `typed` once the user keeps the key's text over the offset saved now. It is not applied: that is Move. */
export function keepOffset(typed: TypedOffsets, key: SavedKey): TypedOffsets {
  const kept = typed[key.id];
  return kept ? { ...typed, [key.id]: { text: kept.text, on: key.timeFrames } } : typed;
}

/** `typed` without the key's text: its saved offset shows. */
export function takeSavedOffset(typed: TypedOffsets, keyId: string): TypedOffsets {
  return Object.fromEntries(Object.entries(typed).filter(([id]) => id !== keyId));
}

/** `typed` with `text` for the key, on top of its saved offset unless something is typed for it already. */
export function typeOffset(typed: TypedOffsets, key: SavedKey, text: string): TypedOffsets {
  return { ...typed, [key.id]: { on: key.timeFrames, ...typed[key.id], text } };
}

/**
 * The typed offsets once the core saved `move` in version `revision`. `sent` is what was typed for that key when it
 * was sent: it is applied (or, by a drag, replaced). What was typed since stays, now on top of the moved offset.
 */
export function offsetsAfterMove(typed: TypedOffsets, move: KeyMove, sent: TypedOffset | undefined, revision: number): TypedOffsets {
  const now = typed[move.keyId];
  if (!now || !isOfMove(move.keyId, now, move)) return typed;
  if (now === sent) return takeSavedOffset(typed, move.keyId);
  return { ...typed, [move.keyId]: { text: now.text, on: move.to, since: revision } };
}

/**
 * The typed offsets once `move` ended in an error. After a refusal (`refused: true`, 4xx) the core wrote nothing for
 * certain, so `sent` is not recorded. Otherwise the core can have saved `move.to`, so `sent` is recorded.
 */
export function offsetsAfterFailedMove(typed: TypedOffsets, move: KeyMove, refused = false): TypedOffsets {
  if (refused) return typed;
  const now = typed[move.keyId];
  return now && isOfMove(move.keyId, now, move) ? { ...typed, [move.keyId]: { ...now, sent: move.to } } : typed;
}

/**
 * The keys whose typed offset would be lost now: it differs from the saved offset, or its Move is still open.
 * One whose text equals the current saved offset is not unapplied, even while `savedChanged` stays recorded.
 */
export function unappliedOffsets(typed: TypedOffsets, move: KeyMove | null, keys?: readonly SavedKey[]): string[] {
  return Object.entries(typed)
    .filter(([id, offset]) => {
      if (isOfMove(id, offset, move)) return true;
      const saved = keys?.find((key) => key.id === id)?.timeFrames;
      if (saved !== undefined && says(offset.text, saved)) return false;
      return offset.savedChanged === true || offset.text !== String(offset.on);
    })
    .map(([id]) => id);
}

/** The unapplied typed offsets whose key is no longer in `keys`. One whose Move is still in flight or typed back is not named. */
export function goneKeyOffsets(typed: TypedOffsets, keys: readonly SavedKey[], move: KeyMove | null = null): { id: string; text: string }[] {
  const present = new Set(keys.map((key) => key.id));
  return Object.entries(typed)
    .filter(([id, offset]) => !present.has(id) && !isOfMove(id, offset, move) && (offset.savedChanged === true || offset.text !== String(offset.on)))
    .map(([id, offset]) => ({ id, text: offset.text }));
}

/** What the user is told is not applied: every key is named when there are several. */
export function offsetsLabel(keyIds: readonly string[]): string {
  if (keyIds.length <= 1) return "a key offset (Move)";
  return `the offsets of keys ${keyIds.slice(0, -1).join(", ")} and ${keyIds.at(-1)} (Move)`;
}
