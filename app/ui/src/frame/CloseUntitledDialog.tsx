import { useEffect, useRef } from "react";
import { unappliedText } from "./saveCheck.ts";

/** Why the user is being asked what to do with an untitled project that has content. */
export type UntitledPromptReason = "close" | "new";

const TITLE: Record<UntitledPromptReason, string> = {
  close: 'Save changes to "Untitled" before closing?',
  new: 'Save changes to "Untitled" before starting a new project?',
};

/**
 * Confirmation dialog shown before closing or replacing an untitled project with content.
 * Offers Save as…, Don't save (discards the untitled project), or Cancel (keeps it open). `unapplied` names what
 * is only on screen: Save as does not save it, and stops with the saved project open.
 */
export function CloseUntitledDialog({
  reason = "close",
  unapplied = [],
  onChoose,
}: {
  reason?: UntitledPromptReason;
  unapplied?: readonly string[];
  onChoose: (choice: "save" | "discard" | "cancel") => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);
  return (
    <dialog ref={ref} aria-labelledby="close-untitled-title" data-testid="close-untitled"
      onCancel={(event) => { event.preventDefault(); onChoose("cancel"); }}>
      <h2 id="close-untitled-title">{TITLE[reason]}</h2>
      <p className="muted">An untitled project lives in the app's data folder until you save it. Don't save deletes it.</p>
      {unapplied.length > 0 ? (
        <p data-testid="close-untitled-unapplied">
          {unappliedText(unapplied)} Save as… does not save it either: the project then stays open, so you can apply it.
        </p>
      ) : null}
      <div className="row">
        <button type="button" onClick={() => onChoose("cancel")}>Cancel</button>
        <button type="button" onClick={() => onChoose("discard")}>Don't save</button>
        <button type="button" className="primary" autoFocus onClick={() => onChoose("save")}>Save as…</button>
      </div>
    </dialog>
  );
}
