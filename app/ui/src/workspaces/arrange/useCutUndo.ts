/** Runs Undo and Redo for the keys, the Edit menu and the removal notice. */
import { useEffect, useEffectEvent } from "react";
import { CoreError } from "@komadirector/core-client";
import { type ProjectView, useCutChanges, useCutSteps } from "../../core/queries.ts";
import { useUi } from "../../state/ui.ts";
import { type EditCommand, disabledEditItems, doneText, editShortcut, isTextField, noticeOver, useCutUndoState } from "./cutUndo.ts";

/**
 * Undoes or redoes the next step of the cuts of `project`, as it is shown. It does nothing without one, and while a
 * removal, move, Undo or Redo is on its way: nothing waits, so nothing runs later than the user meant. A step that cannot
 * run is not sent; Arrange says why.
 */
export function useRunCutStep(project: ProjectView | null | undefined): (command: EditCommand) => void {
  const { mutateAsync } = useCutSteps();
  const { isUnderWay } = useCutChanges();
  return (command) => {
    const step = project?.[command];
    if (!step || isUnderWay(project)) {
      console.info(`arrange: ${command} of the cuts not sent: ${step ? "another change of the cuts is on its way" : "there is no step"}`);
      return;
    }
    const { opening, revision } = project;
    if (step.blocked !== null) {
      console.info(`arrange: ${command} of the cuts not sent: the step is blocked`);
      useCutUndoState.setState({ problem: { opening, revision, text: step.blocked } });
      return;
    }
    useCutUndoState.setState({ problem: null });
    // Not `mutate` with callbacks: they are not called when Arrange is left before the answer.
    mutateAsync({ command, step: step.step, opening }).then(
      () => useCutUndoState.setState({ done: { text: doneText(command, step), back: command === "undo" ? step.cuts : [] } }),
      (error: Error) => {
        console.info(`arrange: ${command} of the cuts did not run (${error instanceof CoreError ? error.type : "no answer"})`);
        useCutUndoState.setState({ problem: { opening, revision, text: error.message } });
      },
    );
  };
}

/**
 * Calls `changed` with whether a text field has the focus: now, and each time the focus moves. Returns what ends that.
 * Not a hook with a state on purpose: a press on a button moves the focus, and a state set by that draws the page, with
 * all that waits to be drawn, before the button is let go. The button could then move away and the click be lost.
 */
export function watchTextFocus(changed: (inText: boolean) => void): () => void {
  const look = () => changed(isTextField(document.activeElement));
  look();
  document.addEventListener("focusin", look);
  document.addEventListener("focusout", look);
  return () => {
    document.removeEventListener("focusin", look);
    document.removeEventListener("focusout", look);
  };
}

/**
 * The keys and the Edit menu: listens for Mod+Z, Mod+Shift+Z and Mod+Y while the Grid is shown, and answers what the
 * menu needs: `onMenu` for a click and the items to show disabled while no text field has the focus (in one, none is).
 * `off`: an update is being installed.
 */
export function useEditCommands(project: ProjectView | null | undefined, off: boolean) {
  const run = useRunCutStep(project);
  const { underWay } = useCutChanges();
  const removed = useCutUndoState((s) => s.removed);
  // Here and not in Arrange: the cuts can change while another workspace is shown.
  const over = !!project && noticeOver(project, removed);
  useEffect(() => {
    if (over) useCutUndoState.setState({ removed: null });
  }, [over]);
  const page = useUi((s) => s.arrangePageId);
  const gridShown = useUi((s) => s.workspace) === "arrange" && !project?.project.pages.some((p) => p.id === page);
  const blocked = () => off || !gridShown || document.querySelector("dialog[open]") !== null;
  const onKey = useEffectEvent((event: KeyboardEvent) => {
    const command = editShortcut(event);
    // A text field undoes its own text, and a part of the page with its own history has taken the key already.
    if (command === null || event.defaultPrevented || isTextField(document.activeElement) || blocked()) return;
    event.preventDefault();
    // Holding the key down takes back one step.
    if (!event.repeat) run(command);
  });
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKey(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);
  const onMenu = (command: EditCommand) => {
    // `execCommand` is the only way for a page to undo in a field what the browser itself would undo there.
    if (isTextField(document.activeElement)) document.execCommand(command);
    else if (!blocked()) run(command);
  };
  return { onMenu, disabled: disabledEditItems({ inText: false, gridShown, underWay, project }) };
}
