/**
 * Shared import UI state: in-flight lock, progressive copy count, error,
 * storyboard summary, soft-limit warning and Undo notice. Kept separate from `imports.ts` so
 * `core/queries.ts` can feed `import.progress` events into it without a circular dependency.
 */
import { create } from "zustand";
import type { ImportNotice } from "./importNotice.ts";

/** What the last storyboard import (FR-5) brought in, and what it could not carry over. */
export interface StoryboardSummary {
  jobId: string;
  cuts: number;
  prompts: number;
  notes: string[];
}

/** An import left the project above the core's soft limit of cuts. */
export interface TooManyCuts {
  count: number;
  limit: number;
}

/** Progress of an active batched cut import. */
export interface ImportProgress {
  done: number;
  total: number;
  imported: number;
  skipped: number;
}

interface ImportState {
  /** True while an import request sequence is running; blocks a second click or drop. */
  importing: boolean;
  progress: ImportProgress | null;
  error: string | null;
  storyboard: StoryboardSummary | null;
  tooMany: TooManyCuts | null;
  /** What the last Import, drop or Add did; null once dismissed or undone. */
  notice: ImportNotice | null;
  dismissStoryboard(): void;
  dismissTooMany(): void;
  dismissNotice(): void;
}

export const useImportState = create<ImportState>((set) => ({
  importing: false,
  progress: null,
  error: null,
  storyboard: null,
  tooMany: null,
  notice: null,
  dismissStoryboard: () => set({ storyboard: null }),
  dismissTooMany: () => set({ tooMany: null }),
  dismissNotice: () => set({ notice: null }),
}));

/**
 * After an import: warn when the project now has more cuts than the core's soft limit (500 is fine, 501 is
 * not). Only a warning: the import has already succeeded, and adding cuts is never refused.
 */
export function noteCutCount(view: { project: { cuts: readonly unknown[] }; cutSoftLimit: number }): void {
  const count = view.project.cuts.length;
  if (count > view.cutSoftLimit) useImportState.setState({ tooMany: { count, limit: view.cutSoftLimit } });
}

/** Human-readable status text while a cut import is running. */
export function importProgressText(progress: ImportProgress | null): string {
  return progress && progress.total > 0 ? `Importing… ${progress.done} / ${progress.total}` : "Importing…";
}
