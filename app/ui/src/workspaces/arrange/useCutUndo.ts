/** Runs Undo and Redo for the keys, the Edit menu and the removal notice. */
import { useCallback, useEffect, useEffectEvent } from "react";
import { CoreError } from "@komadirector/core-client";
import { type ProjectView, useCutSteps } from "../../core/queries.ts";
import { useUi } from "../../state/ui.ts";
import { type EditCommand, disabledEditItems, doneText, editShortcut, isTextField, useCutUndoState } from "./cutUndo.ts";

/**
 * Undoes or redoes the next step of the cuts of `project`: the one there is when all that was asked for before is over.
 * With `only`, that step or none. Settles when it is over; a step that cannot run says why in Arrange.
 */
export function useRunCutStep(project: ProjectView | null | undefined): (command: EditCommand, only?: string) => Promise<void> {
  const { mutateAsync } = useCutSteps();
  return useCallback(async (command, only) => {
    if (!project) return;
    const { opening } = project;
    useCutUndoState.setState({ problem: null });
    // Each call handles its own end: several presses can be on their way.
    await mutateAsync({ command, opening, failed: useCutUndoState.getState().failed, only }).then(
      (ran) => {
        if (!ran) return;
        useCutUndoState.setState({ done: { text: doneText(command, ran.step), back: command === "undo" ? ran.step.cuts : [] } });
      },
      (error: Error) => {
        console.info(`arrange: ${command} of the cuts did not run (${error instanceof CoreError ? error.type : "no answer"})`);
        useCutUndoState.setState({ problem: { opening, revision: project.revision, text: error.message } });
      },
    );
  }, [mutateAsync, project]);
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
  const page = useUi((s) => s.arrangePageId);
  const gridShown = useUi((s) => s.workspace) === "arrange" && !project?.project.pages.some((p) => p.id === page);
  const blocked = () => off || !gridShown || document.querySelector("dialog[open]") !== null;
  const onKey = useEffectEvent((event: KeyboardEvent) => {
    const command = editShortcut(event);
    // A text field undoes its own text, and a part of the page with its own history has taken the key already.
    if (command === null || event.defaultPrevented || isTextField(document.activeElement) || blocked()) return;
    event.preventDefault();
    // Also without a step now: the change or Undo on its way can bring one. Holding the key down takes back one step.
    if (!event.repeat) void run(command);
  });
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKey(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);
  const onMenu = (command: EditCommand) => {
    // `execCommand` is the only way for a page to undo in a field what the browser itself would undo there.
    if (isTextField(document.activeElement)) document.execCommand(command);
    else if (!blocked()) void run(command);
  };
  return { onMenu, disabled: disabledEditItems({ inText: false, gridShown, project }) };
}
