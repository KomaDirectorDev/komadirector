/**
 * In which order the user asked for the saves of intents. A batch comes to its later gaps after a while and must not
 * write an older intent over one saved since. It also goes on after the user left Fill, so the order belongs to the
 * opening of the project, not to one visit to Fill.
 */
import type { IntentDraft } from "./model.ts";
import { type OwnSaves, ownSince, withOwnSave } from "./intentEdits.ts";

/** The moment the user asked for a save, a job or a batch: its place in the order, and how many saves had landed by then. */
export interface IntentClick {
  readonly number: number;
  readonly landed: number;
}

/** The order of the clicks and the saves of one opening. */
export class IntentOrder {
  #clicks = 0;
  #landed = 0;
  /** By gap key: the newest click whose save the core has, and what the user's saves wrote last. */
  readonly #saved = new Map<string, { number: number; wrote: OwnSaves }>();

  /** Notes that the user asked now. To be taken before any wait. */
  click(): IntentClick {
    this.#clicks += 1;
    return { number: this.#clicks, landed: this.#landed };
  }

  /** Whether an intent of the gap that the user asked to save after `click` is saved already. */
  newerSaved(key: string, click: IntentClick): boolean {
    return (this.#saved.get(key)?.number ?? 0) > click.number;
  }

  /** What the user's own saves wrote for the gap since `click`: that is no value from elsewhere. */
  wroteSince(key: string, click: IntentClick): Partial<IntentDraft> {
    return ownSince(this.#saved.get(key)?.wrote ?? {}, click.landed);
  }

  /** The core has saved `values`, asked for at `click`. A late answer of an older click does not hide a newer one. */
  saved(key: string, click: IntentClick, values: Partial<IntentDraft>): void {
    this.#landed += 1;
    const before = this.#saved.get(key);
    this.#saved.set(key, { number: Math.max(before?.number ?? 0, click.number), wrote: withOwnSave(before?.wrote ?? {}, values, this.#landed) });
  }
}

let current: { opening: string; order: IntentOrder } | null = null;

/** The order of the project opening on screen: the same one each time Fill is shown, a new one for another opening. */
export function intentOrderOf(opening: string): IntentOrder {
  if (current?.opening !== opening) current = { opening, order: new IntentOrder() };
  return current.order;
}
