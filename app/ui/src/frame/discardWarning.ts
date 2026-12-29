/**
 * Non-fatal warning when "Don't save" could not move the previous untitled folder away:
 * the project stays in the list of kept projects. Kept outside `projectCommands.ts` so `queries.ts`
 * can record it directly from the lifecycle responses without a circular dependency.
 */
import { create } from "zustand";

interface DiscardWarningState {
  /** Warning from the core when discarding the previous untitled project failed, until dismissed or replaced. */
  warning: string | null;
}

/** Zustand store holding the latest non-fatal untitled-discard warning. */
export const useDiscardWarning = create<DiscardWarningState>(() => ({
  warning: null,
}));
