/**
 * Why preprocessing steps were not saved, kept outside the panel they were changed in: the panel goes away with its
 * cut, for example when splits written meanwhile removed it, and the Grid still has to say that the steps are lost.
 */
import { create } from "zustand";

/** A save of the steps of one cut that failed. */
export interface StepError {
  opening: string;
  cutId: string;
  message: string;
}

/** The failed saves of steps, one for each cut; use `stepErrorsIn` to show them, so another project never does. */
export const useStepErrors = create<{ errors: readonly StepError[] }>(() => ({ errors: [] }));

const othersThan = (errors: readonly StepError[], opening: string, cutId: string) =>
  errors.filter((error) => error.opening !== opening || error.cutId !== cutId);

/** The steps of `cutId` were saved: an earlier failure to save them is not true any more. */
export function stepsSaved(opening: string, cutId: string): void {
  useStepErrors.setState(({ errors }) => ({ errors: othersThan(errors, opening, cutId) }));
}

/** The steps of `cutId` were not saved. */
export function stepsNotSaved(opening: string, cutId: string, error: Error): void {
  console.info(`arrange: the preprocessing steps of cut ${cutId} were not saved`);
  useStepErrors.setState(({ errors }) => ({
    errors: [...othersThan(errors, opening, cutId), {
      opening, cutId, message: `The preprocessing steps of cut ${cutId} were not saved: ${error.message}`,
    }],
  }));
}

/** The user has seen the failures of `opening`. */
export function dismissStepErrors(opening: string): void {
  useStepErrors.setState(({ errors }) => ({ errors: errors.filter((error) => error.opening !== opening) }));
}

/** What the Grid of `opening` says about them; null when there is nothing to say. */
export const stepErrorsIn = (errors: readonly StepError[], opening: string): string | null =>
  errors.filter((error) => error.opening === opening).map((error) => error.message).join(". ") || null;
