/**
 * What was typed for a gap that is gone: the cuts changed while the user was editing, by the assistant for
 * example, so nothing on screen can take the input any more. It is not kept to be applied later: the user is told once
 * what was dropped, with its text to copy (`DroppedInputs.tsx`).
 */
import { type FieldDraft, isUnsaved } from "../../state/fieldDraft.ts";
import type { PromptField } from "./draftedTexts.ts";
import { type Gap, type GapPair, type IntentDraft, gapRecord, readIntent } from "./model.ts";
import { type SuggestionsByGap, suggestionsFor } from "./stepSuggestions.ts";

/** One input that was dropped because its gap or key is gone. */
export interface DroppedInput {
  /** The gap's key. */
  gap: string;
  /** What it was, such as "the prompt". */
  what: string;
  /** What was typed; null when it was no text (a mask). */
  text: string | null;
  /** Why it was dropped: its gap is gone (default), or its key is gone while the gap stayed. */
  reason?: "gap" | "key";
}

/** The dropped inputs by gap, in the order they were dropped. */
export function droppedByGap(all: readonly DroppedInput[]): [gap: string, inputs: DroppedInput[]][] {
  const gaps = new Map<string, DroppedInput[]>();
  for (const input of all) gaps.set(input.gap, [...(gaps.get(input.gap) ?? []), input]);
  return [...gaps];
}

/** Everything written in an intent, one part per line. */
export const intentText = (draft: IntentDraft): string =>
  [draft.description, ...draft.steps.map((step) => step.text), draft.camera, draft.keep, draft.avoid]
    .map((part) => part.trim()).filter(Boolean).join("\n");

/** The project's gaps now: those that can be shown, and the records, which outlive them. */
export interface GapsNow {
  gaps: readonly Pick<GapPair, "key">[];
  records: readonly Gap[];
}

/** The drafts whose gap is gone: the `keys` of all of them, and the `inputs` that say something else than the project. */
export interface GoneDrafts {
  keys: string[];
  inputs: DroppedInput[];
}

/** A draft under `key`; `same` tells whether the gap's record, or none, holds the same. */
interface GapDraft {
  key: string;
  input: DroppedInput;
  same: (record: Gap | null) => boolean;
}

/** `drafts` whose gap is gone. One that is `saving` is left for when that is over. */
function gone(drafts: readonly GapDraft[], { gaps, records }: GapsNow, saving: (key: string) => boolean): GoneDrafts {
  const left = drafts.filter(({ key, input }) => !saving(key) && !gaps.some((gap) => gap.key === input.gap));
  return {
    keys: left.map(({ key }) => key),
    inputs: left.filter(({ input, same }) => !same(gapRecord(records, input.gap))).map(({ input }) => input),
  };
}

/** The intent drafts, by gap key, whose gap is gone. */
export const goneIntents = (drafts: Readonly<Record<string, IntentDraft>>, now: GapsNow, saving: (key: string) => boolean): GoneDrafts =>
  gone(Object.entries(drafts).map(([key, draft]) => ({
    key, input: { gap: key, what: "the intent", text: intentText(draft) },
    same: (record) => JSON.stringify(draft) === JSON.stringify(readIntent(record)),
  })), now, saving);

/** The typed prompt texts not saved yet, by `<field> <gap key>`, whose gap is gone. */
export const gonePrompts = (drafts: Readonly<Record<string, FieldDraft<string>>>, now: GapsNow, saving: (key: string) => boolean): GoneDrafts =>
  gone(Object.entries(drafts).filter(([, draft]) => isUnsaved(draft)).map(([key, { value }]) => {
    const [field, gap] = key.split(" ") as [PromptField, string];
    return {
      key, input: { gap, what: field === "text" ? "the prompt" : "the negative prompt", text: value },
      same: (record) => value === (record?.prompt[field] ?? ""),
    };
  }), now, saving);

/**
 * The suggested intent steps, by gap key, whose gap is gone. Hidden unedited steps are cleaned up without a line.
 * When another client deletes a cut, the gap's record is removed from `records` too; `previousRecords` keeps the
 * description it had right before the deletion so unedited suggestions that were visible are still named.
 */
export function goneSuggestions(
  all: SuggestionsByGap,
  drafts: Readonly<Record<string, IntentDraft>>,
  { gaps, records }: GapsNow,
  previousRecords: readonly Gap[] = [],
): GoneDrafts {
  const keys: string[] = [];
  const inputs: DroppedInput[] = [];
  for (const key of Object.keys(all)) {
    if (gaps.some((gap) => gap.key === key)) continue;
    keys.push(key);
    const record = gapRecord(records, key) ?? gapRecord(previousRecords, key);
    const description = drafts[key]?.description || readIntent(record).description;
    const visible = suggestionsFor(all, key, description);
    for (const item of visible?.items ?? []) {
      inputs.push({ gap: key, what: "a suggested step", text: item.text });
    }
  }
  return { keys, inputs };
}
