/**
 * Why preprocessing steps were not saved, kept outside the panel they were changed in: the panel goes away with its
 * cut, for example when splits written meanwhile removed it, and the Grid still has to say that the steps are lost.
 */
import { create } from "zustand";

/** The saves of steps that failed in one opening of a project since the user last saved some. */
export interface StepErrors {
  opening: string | null;
  errors: readonly string[];
}

/** The failed saves of steps; use `stepErrorsIn` to show them, so another project never does. */
export const useStepErrors = create<StepErrors>(() => ({ opening: null, errors: [] }));

/** The user saves steps in `opening`: what failed before was seen. A save still on its way can fail after this. */
export function stepsSaving(opening: string): void {
  useStepErrors.setState({ opening, errors: [] });
}

/** The steps of `cutId` were not saved. Nothing is kept once steps were saved in another opening. */
export function stepsNotSaved(opening: string, cutId: string, error: Error): void {
  if (useStepErrors.getState().opening !== opening) return;
  console.info(`arrange: the preprocessing steps of cut ${cutId} were not saved`);
  useStepErrors.setState(({ errors }) => ({
    errors: [...errors, `The preprocessing steps of cut ${cutId} were not saved: ${error.message}`],
  }));
}

/** What the Grid of `opening` says about them; null when there is nothing to say. */
export const stepErrorsIn = (state: StepErrors, opening: string): string | null =>
  state.opening === opening && state.errors.length > 0 ? state.errors.join(". ") : null;
