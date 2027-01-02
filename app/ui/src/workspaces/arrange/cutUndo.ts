/**
 * Undo and Redo of the cuts in the Grid (#121): what the keys, the Edit menu and the notice after a removal do. The
 * core keeps the steps and names the next ones in the project (`undo`, `redo`); this decides only when a key or a
 * menu entry means them. In a text field both stay the text's own.
 */
import type { Schema } from "@komadirector/core-client";
import { create } from "zustand";

/** The next step of the cuts, as the project view names it. */
export type CutStep = Schema<"CutStepView">;

/** Which way a key or a menu entry goes. */
export type EditCommand = "undo" | "redo";

/** The project fields these decisions need. */
export interface CutSteps {
  opening: string;
  revision: number;
  undo: CutStep | null;
  redo: CutStep | null;
}

/** Input types that hold no text: Undo there means the cuts. */
const NO_TEXT = new Set(["button", "checkbox", "color", "file", "image", "radio", "range", "reset", "submit"]);

/** Whether `element` is a field in which text is typed, so that Undo and Redo belong to its text. */
export function isTextField(element: Element | null): boolean {
  if (element instanceof HTMLTextAreaElement) return true;
  if (element instanceof HTMLInputElement) return !NO_TEXT.has(element.type);
  return element instanceof HTMLElement && element.isContentEditable;
}

type EditKey = Pick<KeyboardEvent, "key" | "code" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">;

/**
 * The command a key event asks for: Mod+Z, Mod+Shift+Z or Mod+Y. Letters are matched as `isSaveShortcut` does: by the
 * key's position only for a layout without Latin letters or while an IME is composing.
 */
export function editShortcut(e: EditKey): EditCommand | null {
  if (!(e.ctrlKey || e.metaKey) || e.altKey) return null;
  const byPosition = e.key === "Process" || (e.key.length === 1 && e.key.charCodeAt(0) > 127);
  const is = (letter: "z" | "y") => e.key.toLowerCase() === letter || (byPosition && e.code === `Key${letter.toUpperCase()}`);
  if (is("z")) return e.shiftKey ? "redo" : "undo";
  return is("y") && !e.shiftKey ? "redo" : null;
}

/** Where the user is: what decides which Undo is meant. */
export interface EditSituation {
  /** A text field has the focus. */
  inText: boolean;
  /** Arrange shows the Grid, not a page being split. */
  gridShown: boolean;
  /** A removal, move, Undo or Redo of the cuts is on its way. */
  underWay: boolean;
  project: CutSteps | null | undefined;
}

/** The Edit menu items to show disabled: on in a text field, and in the Grid when the next step can run now. */
export function disabledEditItems({ inText, gridShown, underWay, project }: EditSituation): ("edit.undo" | "edit.redo")[] {
  if (inText) return [];
  const can = (step: CutStep | null | undefined) => gridShown && !underWay && !!step && step.blocked === null;
  return [...(can(project?.undo) ? [] : ["edit.undo" as const]), ...(can(project?.redo) ? [] : ["edit.redo" as const])];
}

/** "Removed 2 cuts". */
export function removedText(step: CutStep): string {
  return `Removed ${step.cuts.length} ${step.cuts.length === 1 ? "cut" : "cuts"}`;
}

/** What a screen reader hears after a step ran. */
export function doneText(command: EditCommand, step: CutStep): string {
  const cuts = step.cuts.length === 1 ? "1 cut is" : `${step.cuts.length} cuts are`;
  if (step.kind === "remove") return command === "undo" ? `Undone: ${cuts} back.` : `Done again: ${cuts} removed.`;
  return command === "undo" ? "Undone: the cuts are in their order from before." : "Done again: the new order of the cuts.";
}

/** What an Undo or Redo did: the text for the screen reader, and the cuts that are back, to select and show. */
export interface StepDone {
  text: string;
  back: readonly string[];
}

interface CutUndoState {
  /** The removal just made here, which has the notice: its step, and the project's revision it made. */
  removed: { step: string; revision: number } | null;
  /** Why the last Undo or Redo did not run; shown until the project changes. */
  problem: { opening: string; revision: number; text: string } | null;
  /** The last step that ran here. */
  done: StepDone | null;
}

/** The page's own part of Undo: which removal has the notice, and how the last Undo or Redo ended. */
export const useCutUndoState = create<CutUndoState>(() => ({
  removed: null,
  problem: null,
  done: null,
}));

/** The removal that the notice offers to undo: the one just made, while it is the newest step and can run. */
export function removalToNotice(project: CutSteps, removed: CutUndoState["removed"]): CutStep | null {
  const step = project.undo;
  return step && step.step === removed?.step && step.blocked === null ? step : null;
}

/** Whether the notice is over for good: `project` is not older than the removal, and something came after it. */
export function noticeOver(project: CutSteps, removed: CutUndoState["removed"]): boolean {
  return removed !== null && project.revision >= removed.revision && removalToNotice(project, removed) === null;
}
