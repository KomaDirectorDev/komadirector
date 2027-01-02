/**
 * Intent steps a prompt plugin suggested and the user has not added yet, kept per gap: showing another gap or
 * Advanced takes them off the screen, not away. They belong to the description they were made for: the user's own
 * change of the description discards them, and unedited ones hide when the description changes elsewhere. One the user
 * edited stays visible and counted with a question to keep it over the new description or drop it. No answer
 * of the plugin replaces an edited one, also when the user asks again for the same description.
 */
import type { Schema } from "@komadirector/core-client";
import { useCallback, useEffect, useRef, useState } from "react";

/** A suggested step, whose text can be edited before it is added. */
export type Suggestion = Schema<"IntentStep"> & {
  id: number;
  /** The text the plugin suggested; differs from `text` once the user has edited it. */
  original: string;
  /** Typed in while the question about a changed description was open: edited, also when it is back to `original`. */
  editedWhileAsked?: true;
};

/** Whether the user has edited `step` away from what the plugin suggested, or while they were asked about it. */
export const isEditedSuggestion = (step: Suggestion): boolean => step.text !== step.original || step.editedWhileAsked === true;

/** The suggestions of one gap. */
export interface GapSuggestions {
  /** The description they were asked for. */
  description: string;
  items: Suggestion[];
  /** Whether the plugin still works on them. */
  suggesting: boolean;
  /** Why there are none, if so. */
  message: string;
  /** The gap's description changed elsewhere while edited suggestions were waiting. */
  descriptionChanged?: true;
}

/** The suggestions by gap key. */
export type SuggestionsByGap = Readonly<Record<string, GapSuggestions>>;

/** Notice shown when a new Suggest steps response is discarded because the description changed under edited suggestions. */
export const SUGGESTIONS_DISCARDED_MESSAGE =
  "The description changed while steps were being suggested; the new suggestions were not applied.";

/**
 * The suggestions of `gap` for `description`. Saving a description trims it, which changes nothing here. When
 * `description` changed elsewhere, unedited suggestions are hidden; edited ones stay with `descriptionChanged: true`
 * until the user keeps or drops them, keeping any message or error on screen.
 */
export function suggestionsFor(all: SuggestionsByGap, gap: string, description: string): GapSuggestions | undefined {
  const own = all[gap];
  if (!own) return undefined;
  if (own.description.trim() === description.trim()) return own;
  const edited = own.items.filter(isEditedSuggestion);
  if (edited.length === 0) return undefined;
  return { ...own, items: edited, suggesting: false, descriptionChanged: true };
}

/**
 * Clears `editedWhileAsked` once a gap's description matches `own.description` again (the conflict prompt is gone),
 * so a suggestion reverted to its original text while the prompt was open is unedited again.
 */
export function liveSuggestions(all: SuggestionsByGap, descriptionOfGap: (gap: string) => string | undefined): SuggestionsByGap {
  let changed = false;
  const next: Record<string, GapSuggestions> = {};
  for (const [gap, own] of Object.entries(all)) {
    const description = descriptionOfGap(gap);
    if (description !== undefined && own.description.trim() === description.trim() && own.items.some((item) => item.editedWhileAsked)) {
      changed = true;
      next[gap] = { ...own, items: own.items.map(({ id, text, original, at }) => ({ id, text, original, at })) };
    } else {
      next[gap] = own;
    }
  }
  return changed ? next : all;
}

/** Keeps the edited suggestions of `gap` over `description`, dropping unedited ones from the old description. */
export function keepSuggestions(all: SuggestionsByGap, gap: string, description: string): SuggestionsByGap {
  const own = all[gap];
  if (!own) return all;
  // The question is answered: from here on only the text tells whether one is edited.
  const edited = own.items.filter(isEditedSuggestion).map(({ id, text, original, at }) => ({ id, text, original, at }));
  if (edited.length === 0) return Object.fromEntries(Object.entries(all).filter(([key]) => key !== gap));
  return { ...all, [gap]: { description, items: edited, suggesting: false, message: "" } };
}

/** `all` once the user typed `text` for the suggestion `id` of `gap`, whose description is `description` now. */
export function editSuggestion(all: SuggestionsByGap, gap: string, id: number, text: string, description: string): SuggestionsByGap {
  const own = all[gap];
  if (!own) return all;
  const asked = suggestionsFor(all, gap, description)?.descriptionChanged === true;
  const items = own.items.map((item) => (item.id === id ? { ...item, text, ...(asked && { editedWhileAsked: true as const }) } : item));
  return { ...all, [gap]: { ...own, items } };
}

/**
 * `all` with the `steps` the plugin answered for `gap`, whose description is `description` now. They replace the unedited
 * suggestions and come after the edited ones, which keep their order and IDs, so a field being typed in keeps the focus.
 * An answer made from an earlier description is not applied while one is edited, and says so in `message`.
 */
export function withAnswer(all: SuggestionsByGap, gap: string, steps: readonly Schema<"IntentStep">[], description: string): SuggestionsByGap {
  const own = all[gap];
  if (!own) return all;
  if (suggestionsFor(all, gap, description)?.descriptionChanged) {
    return { ...all, [gap]: { ...own, message: SUGGESTIONS_DISCARDED_MESSAGE } };
  }
  const sameDescription = own.description.trim() === description.trim();
  const cleaned = sameDescription ? own.items.map(({ id, text, original, at }) => ({ id, text, original, at })) : own.items;
  const edited = cleaned.filter(isEditedSuggestion);
  const firstId = Math.max(-1, ...edited.map((item) => item.id)) + 1;
  return { ...all, [gap]: {
    ...own,
    items: [...edited, ...steps.map((step, i) => ({ ...step, id: firstId + i, original: step.text }))],
    message: steps.length > 0 ? "" : "The prompt plugin returned no steps.",
  } };
}

/** What `useStepSuggestions` gives the inspector. */
export interface StepSuggestions {
  all: SuggestionsByGap;
  /**
   * Asks `propose` for steps for the gap. It goes on while another gap is shown, and its answer goes to this one, after the
   * edited suggestions (`withAnswer`). `descriptionNow` is asked then: the description can be another one by that time.
   */
  suggest(
    gap: string, description: string, propose: (signal: AbortSignal) => Promise<Schema<"IntentStep">[]>, descriptionNow: () => string,
  ): Promise<void>;
  /** Replaces the text of one suggestion of the gap, whose description is `description` now. */
  edit(gap: string, id: number, text: string, description: string): void;
  /** Takes one away: it was added or dismissed. */
  remove(gap: string, id: number): void;
  /** Keeps the gap's edited suggestions over a new saved description. */
  keep(gap: string, description: string): void;
  /** Drops all of the gap, also those still being made. */
  discard(gap: string): void;
  /** Reconciles stored suggestions against current descriptions (clears stale `editedWhileAsked` once a conflict clears). */
  reconcile(descriptionOfGap: (gap: string) => string | undefined): void;
}

/** The suggested steps of every gap, until the inspector goes away. */
export function useStepSuggestions(): StepSuggestions {
  const [all, setAll] = useState<SuggestionsByGap>({});
  const requests = useRef(new Map<string, AbortController>());
  useEffect(() => {
    const running = requests.current;
    return () => {
      for (const request of running.values()) request.abort();
      running.clear();
    };
  }, []);

  const change = useCallback((gap: string, patch: (own: GapSuggestions) => Partial<GapSuggestions>) =>
    setAll((prev) => (prev[gap] ? { ...prev, [gap]: { ...prev[gap], ...patch(prev[gap]) } } : prev)), []);

  const suggest = useCallback<StepSuggestions["suggest"]>(async (gap, description, propose, descriptionNow) => {
    requests.current.get(gap)?.abort();
    const controller = new AbortController();
    requests.current.set(gap, controller);
    setAll((prev) => {
      const own = prev[gap];
      const same = own && own.description.trim() === description.trim();
      return { ...prev, [gap]: { description, items: same ? own.items : [], suggesting: true, message: "" } };
    });
    try {
      const steps = await propose(controller.signal);
      if (controller.signal.aborted) return;
      console.info(`fill: ${steps.length} step(s) suggested for a gap`);
      const now = descriptionNow();
      if (now.trim() !== description.trim()) console.info("fill: the description changed since they were asked for; edited suggestions are not replaced");
      setAll((prev) => withAnswer(prev, gap, steps, now));
    } catch (error) {
      if (controller.signal.aborted) return;
      console.info("fill: suggesting steps failed; the intent card says why");
      change(gap, () => ({ message: error instanceof Error ? error.message : String(error) }));
    } finally {
      if (requests.current.get(gap) === controller) {
        requests.current.delete(gap);
        change(gap, () => ({ suggesting: false }));
      }
    }
  }, [change]);

  const edit = useCallback((gap: string, id: number, text: string, description: string) =>
    setAll((prev) => editSuggestion(prev, gap, id, text, description)), []);

  const remove = useCallback((gap: string, id: number) =>
    change(gap, ({ items }) => ({ items: items.filter((item) => item.id !== id) })), [change]);

  const keep = useCallback((gap: string, description: string) => {
    requests.current.get(gap)?.abort();
    requests.current.delete(gap);
    console.info("fill: the user keeps edited suggested steps over the new description");
    setAll((prev) => keepSuggestions(prev, gap, description));
  }, []);

  const discard = useCallback((gap: string) => {
    requests.current.get(gap)?.abort();
    requests.current.delete(gap);
    setAll((prev) => (prev[gap] ? Object.fromEntries(Object.entries(prev).filter(([key]) => key !== gap)) : prev));
  }, []);

  const reconcile = useCallback((descriptionOfGap: (gap: string) => string | undefined) =>
    setAll((prev) => liveSuggestions(prev, descriptionOfGap)), []);

  return { all, suggest, edit, remove, keep, discard, reconcile };
}
