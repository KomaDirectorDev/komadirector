/**
 * The page's own writes of prompt texts in one opening of the project. Each has an identifier, which goes with the
 * request. They belong to the opening, not to one visit to Fill: a save waits for the field's save before it, also
 * when another visit sent that one, so the core gets them in the order asked.
 *
 * The project names the last write of each field (`promptWrites`), so a write is known to be in from its answer or from
 * the version that names it, whichever comes first (`answered`, `named`), and what follows it is done then, once. Nobody
 * compares texts to find out whose a text is.
 */
import type { Scoped } from "../../core/projectScope.ts";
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

/** A request that is about to go out. */
export interface NewWrite {
  /** The identifier it carries. */
  id: string;
  gap: string;
  texts: DraftedTexts;
  by: string | null;
  /** Its fields that held the same words already, with who wrote them: not a plugin. They stay theirs. */
  stays?: Readonly<Partial<Record<PromptField, string | null>>>;
  /**
   * What follows once the write is in the project: called once, with the version it made. `overtaken` are its fields to
   * which a newer write of this page went out before that was known: they will not keep its text.
   */
  onIn: (at: Scoped, overtaken: readonly PromptField[]) => void;
}

/** A request that went out. */
export interface SentWrite extends NewWrite {
  /** Its place in the order in which this page's writes went out. */
  readonly number: number;
  /** `unanswered`: its answer was lost, so it can be in the project, still go in, or never have arrived. */
  readonly state: "sent" | "unanswered" | "in";
  /** The project revision it made, once it is in. */
  readonly revision?: number;
}

/** What a version says about one of the page's own writes. */
export interface NamedWrite {
  write: SentWrite;
  /** A newer write of this page to the field was in already: this one came late and replaced it. */
  late: boolean;
}

/** `over`: its request ended. `told`: the log says already that a newer write is in and this one was not seen. */
type OpenWrite = { -readonly [Key in keyof SentWrite]: SentWrite[Key] } & { over?: boolean; told?: boolean };

const keyOf = (gap: string, field: PromptField) => `${field} ${gap}`;

/** The prompt writes of one opening. */
export class PromptWrites {
  /** By field and gap: the last write asked for, until it is over. */
  readonly #last = new Map<string, QueuedWrite>();
  /** By identifier: the requests that went out, until they were refused or a version showed them. */
  readonly #sent = new Map<string, OpenWrite>();
  /** By field and gap: the newest write that is in. */
  readonly #newestIn = new Map<string, number>();
  /** By field and gap: who wrote the text that is in the project, and since which revision that holds. */
  readonly #writers = new Map<string, { by: string | null; revision: number }>();
  #count = 0;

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

  /** Notes a request right before it goes out. */
  begin(write: NewWrite): SentWrite {
    const open: OpenWrite = { ...write, number: (this.#count += 1), state: "sent" };
    this.#sent.set(open.id, open);
    return open;
  }

  /** The core took the write and answered with version `at`. */
  answered({ id }: SentWrite, at: Scoped): void {
    const write = this.#sent.get(id);
    if (!write) return;
    write.over = true;
    this.#isIn(write, at);
  }

  /** The write is in the project since version `at`: does what follows it, unless that is done already. */
  #isIn(write: OpenWrite, at: Scoped): void {
    if (write.state === "in") return;
    if (write.state === "unanswered") console.info("fill: a prompt save without an answer is in the project after all");
    write.state = "in";
    write.revision = at.revision;
    for (const field of fieldsOf(write)) {
      const key = keyOf(write.gap, field);
      this.#newestIn.set(key, Math.max(write.number, this.#newestIn.get(key) ?? 0));
    }
    for (const other of this.#sent.values()) {
      if (other.state !== "unanswered" || other.told || other.number > write.number || other.gap !== write.gap) continue;
      if (!fieldsOf(other).some((field) => write.texts[field] !== undefined)) continue;
      other.told = true;
      console.info("fill: a prompt save without an answer was not seen in the project before a newer one was in");
    }
    const newer = [...this.#sent.values()].filter((other) => other.state !== "in" && other.number > write.number && other.gap === write.gap);
    write.onIn(at, fieldsOf(write).filter((field) => newer.some(({ texts }) => texts[field] !== undefined)));
  }

  /** The core refused the write: nothing of it is in the project. */
  refused({ id }: SentWrite): void {
    this.#sent.delete(id);
  }

  /** The answer to the write was lost. True when a version has named it already, so that it is in. */
  unanswered({ id }: SentWrite): boolean {
    const write = this.#sent.get(id);
    if (!write) return false;
    write.over = true;
    if (write.state === "in") {
      console.info("fill: a prompt save without an answer is in the project");
      return true;
    }
    write.state = "unanswered";
    return false;
  }

  /** Version `at`, the one the write made, names `id` as the last write of the gap's field. Undefined when it is not this page's. */
  named(id: string, gap: string, field: PromptField, at: Scoped): NamedWrite | undefined {
    const write = this.#sent.get(id);
    if (!write) return undefined;
    const late = write.number < (this.#newestIn.get(keyOf(gap, field)) ?? 0);
    this.#isIn(write, at);
    return { write, late };
  }

  /** The newest write to the gap's field that is on its way: it can still go in after what the project has now. */
  onItsWay(gap: string, field: PromptField): SentWrite | undefined {
    return [...this.#sent.values()].findLast((write) => write.state === "sent" && write.gap === gap && write.texts[field] !== undefined);
  }

  /** Notes who wrote the text that the gap's field has in version `revision`; null is the user or not known. */
  noteWriter(gap: string, field: PromptField, by: string | null, revision: number): void {
    this.#writers.set(keyOf(gap, field), { by, revision });
  }

  /**
   * Who wrote the text of the gap's field in version `revision`: undefined when no write of it was seen in this opening,
   * null for the user, or when it is not known, also because the text was written after that version.
   */
  writer(gap: string, field: PromptField, revision: number): string | null | undefined {
    const noted = this.#writers.get(keyOf(gap, field));
    return noted && (noted.revision <= revision ? noted.by : null);
  }

  /** A version of `revision` was looked at: no later one names a write from before it for the first time. */
  shown(revision: number): void {
    for (const [id, write] of this.#sent) {
      if (write.over && write.state === "in" && write.revision !== undefined && write.revision <= revision) this.#sent.delete(id);
    }
  }

  /** How many writes have no answer and were not seen in the project. */
  get unknown(): number {
    return [...this.#sent.values()].filter(({ state }) => state === "unanswered").length;
  }
}

/** Whose the field's text is once `write` is in. */
export const writerIn = ({ by, stays }: SentWrite, field: PromptField): string | null => {
  const stayed = stays?.[field];
  return stayed === undefined ? by : stayed;
};

const fieldsOf = ({ texts }: { texts: DraftedTexts }): PromptField[] => PROMPT_FIELDS.filter((field) => texts[field] !== undefined);

let current: { opening: string; writes: PromptWrites } | null = null;

/** The prompt writes of the project opening on screen: the same ones each time Fill is shown, none for another opening. */
export function promptWritesOf(opening: string): PromptWrites {
  if (current?.opening !== opening) {
    const unknown = current?.writes.unknown ?? 0;
    if (unknown > 0) console.info(`fill: ${unknown} prompt save(s) without an answer were not seen in the project before it was left`);
    current = { opening, writes: new PromptWrites() };
  }
  return current.writes;
}
