/**
 * The page's own writes of prompt texts in one opening of the project. Each has an identifier, which goes with the
 * request. They belong to the opening, not to one visit to Fill: a save waits for the field's save before it, also
 * when another visit sent that one, so the core gets them in the order asked.
 */
import { type DraftedTexts, PROMPT_FIELDS, type PromptField } from "./draftedTexts.ts";
import { overWithin } from "./intentOrder.ts";

/** What a field's place in the queue holds: the text asked for, who wrote it (null: the user) and when it is over. */
export interface QueuedWrite {
  readonly value: string;
  readonly by: string | null;
  /** The visit to Fill that asked: only that one shows the text as saved when the write is over. */
  readonly visit: symbol;
  readonly done: Promise<void>;
}

/** A write as it is asked for. */
export interface AskedWrite {
  gap: string;
  texts: DraftedTexts;
  by: string | null;
  visit: symbol;
}

const keyOf = (gap: string, field: PromptField) => `${field} ${gap}`;

/** The prompt writes of one opening. */
export class PromptWrites {
  /** By field and gap: the last write asked for, until it is over. */
  readonly #last = new Map<string, QueuedWrite>();

  /** The last write asked for in the gap's field that is not over yet. */
  last(gap: string, field: PromptField): QueuedWrite | undefined {
    return this.#last.get(keyOf(gap, field));
  }

  /**
   * Runs `send` with a new identifier once the writes before it to the same fields are over, at once when there are
   * none. It waits for at most `limitMs`: a request may never be answered. Settles as `send` does.
   */
  inTurn({ gap, texts, by, visit }: AskedWrite, limitMs: number, send: (writeId: string) => Promise<void>): Promise<void> {
    const fields = PROMPT_FIELDS.flatMap((field) => (texts[field] === undefined ? [] : [{ key: keyOf(gap, field), value: texts[field] }]));
    const before = new Set(fields.flatMap(({ key }) => this.#last.get(key)?.done ?? []));
    const run = async () => {
      if (before.size > 0) {
        console.info("fill: a prompt waits for the gap's previous one");
        const ended = await Promise.all([...before].map((request) => overWithin(request, limitMs)));
        if (ended.includes(false)) console.info(`fill: the gap's previous prompt has no answer after ${limitMs} ms; the next one goes on`);
      }
      await send(crypto.randomUUID());
    };
    const done = run();
    const entries = fields.map(({ key, value }) => ({ key, entry: { value, by, visit, done } }));
    for (const { key, entry } of entries) this.#last.set(key, entry);
    const forget = () => {
      for (const { key, entry } of entries) if (this.#last.get(key) === entry) this.#last.delete(key);
    };
    done.then(forget, forget);
    return done;
  }
}

let current: { opening: string; writes: PromptWrites } | null = null;

/** The prompt writes of the project opening on screen: the same ones each time Fill is shown, none for another opening. */
export function promptWritesOf(opening: string): PromptWrites {
  if (current?.opening !== opening) current = { opening, writes: new PromptWrites() };
  return current.writes;
}
