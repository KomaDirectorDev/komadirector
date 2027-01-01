/**
 * In which order the user asked for the saves of intents. A batch comes to its later gaps after a while and must not
 * write an older intent over one saved since. It also goes on after the user left Fill, so the order belongs to the
 * opening of the project, not to one visit to Fill. So do the requests on their way: a batch waits for a newer save that
 * is not answered yet, also when another visit to Fill sent it.
 */
import { CoreError } from "@komadirector/core-client";
import type { IntentDraft } from "./model.ts";
import { type OwnSaves, ownSince, withOwnSave } from "./intentEdits.ts";

/** The moment the user asked for a save, a job or a batch: its place in the order, and how many saves had landed by then. */
export interface IntentClick {
  readonly number: number;
  readonly landed: number;
}

/**
 * Whether a save that failed with `error` has written nothing for certain: the core refused it. After any other error,
 * such as a lost answer, the core can have saved it. A save given up after several refusals has the last one as its cause.
 */
function wroteNothing(error: unknown): boolean {
  const answer = error instanceof Error && !(error instanceof CoreError) ? error.cause : error;
  return answer instanceof CoreError && answer.status >= 400 && answer.status < 500;
}

/** The order of the clicks and the saves of one opening. */
export class IntentOrder {
  #clicks = 0;
  #landed = 0;
  /** By gap key: the newest click whose save the core has, and what the user's saves wrote last. */
  readonly #saved = new Map<string, { number: number; wrote: OwnSaves }>();

  /** By gap key: the last request, until it is over. The next one waits for it, so the core gets them in the order asked. */
  readonly #last = new Map<string, Promise<void>>();
  /** By gap key: the clicks whose save the core may have without the page knowing: on its way, or its answer was lost. */
  readonly #unanswered = new Map<string, Set<number>>();

  /** Notes that the user asked now. To be taken before any wait. */
  click(): IntentClick {
    this.#clicks += 1;
    return { number: this.#clicks, landed: this.#landed };
  }

  /** Whether an intent of the gap that the user asked to save after `click` is saved already. */
  newerSaved(key: string, click: IntentClick): boolean {
    return (this.#saved.get(key)?.number ?? 0) > click.number;
  }

  /**
   * Whether a save of the gap that the user asked for after `click` has no answer: it is on its way, or its answer was
   * lost. The core may have it, so an older intent must not be written over it.
   */
  newerUnanswered(key: string, click: IntentClick): boolean {
    return [...(this.#unanswered.get(key) ?? [])].some((number) => number > click.number);
  }

  /**
   * Runs `send`, the save of the gap's intent asked for at `click`, once the gap's request before it is over, whichever
   * visit to Fill sent that one. It waits for at most `limitMs`: a request may never be answered. `send` then has to ask
   * `newerSaved` and `newerUnanswered`. Settles as `send` does.
   */
  inTurn(key: string, click: IntentClick, limitMs: number, send: () => Promise<void>): Promise<void> {
    const before = this.#last.get(key);
    const unanswered = this.#unanswered.get(key) ?? new Set<number>();
    this.#unanswered.set(key, unanswered.add(click.number));
    const run = async () => {
      if (before) await over(before, limitMs);
      try {
        await send();
      } catch (error) {
        if (wroteNothing(error)) unanswered.delete(click.number);
        throw error;
      }
      unanswered.delete(click.number);
    };
    const done = run();
    this.#last.set(key, done);
    const forget = () => {
      if (this.#last.get(key) === done) this.#last.delete(key);
    };
    done.then(forget, forget);
    return done;
  }

  /** What the user's own saves wrote for the gap since `click`: that is no value from elsewhere. */
  wroteSince(key: string, click: IntentClick): Partial<IntentDraft> {
    return ownSince(this.#saved.get(key)?.wrote ?? {}, click.landed);
  }

  /** The core has saved `values`, asked for at `click`. A late answer of an older click does not hide a newer one. */
  saved(key: string, click: IntentClick, values: Partial<IntentDraft>): void {
    this.#landed += 1;
    const before = this.#saved.get(key);
    const unanswered = this.#unanswered.get(key);
    for (const number of unanswered ?? []) if (number < click.number) unanswered?.delete(number); // `newerSaved` covers it now
    this.#saved.set(key, { number: Math.max(before?.number ?? 0, click.number), wrote: withOwnSave(before?.wrote ?? {}, values, this.#landed) });
  }
}

/** Waits until `request` is over, for at most `limitMs`; true when it is. Its failure is reported to its own caller. */
export async function overWithin(request: Promise<unknown>, limitMs: number): Promise<boolean> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<"late">((resolve) => (timer = setTimeout(() => resolve("late"), limitMs)));
  const ended = await Promise.race([request.then(() => undefined, () => undefined), late]);
  clearTimeout(timer);
  return ended !== "late";
}

/** Waits for the gap's intent before this one, and says so in the log. */
async function over(request: Promise<void>, limitMs: number): Promise<void> {
  console.info("fill: an intent waits for the gap's previous one");
  if (!(await overWithin(request, limitMs))) console.info(`fill: the gap's previous intent has no answer after ${limitMs} ms; the next one goes on`);
}

let current: { opening: string; order: IntentOrder } | null = null;

/** The order of the project opening on screen: the same one each time Fill is shown, a new one for another opening. */
export function intentOrderOf(opening: string): IntentOrder {
  if (current?.opening !== opening) current = { opening, order: new IntentOrder() };
  return current.order;
}
