import { useEffect, useRef } from "react";
import type { PendingSwitch } from "./projectCommands.ts";

const ACTION: Record<PendingSwitch["kind"], string> = {
  new: "Creating a new project",
  open: "Opening another project",
  close: "Closing the project",
  quit: "Closing the app",
  restart: "Restarting the core",
};

/**
 * New, Open and Close, ending the app and Restart core cancel every queued and running job (scenario
 * review B3): ask before, the way Save as refuses while jobs run. "Go back" is the default, so Enter never throws work away. Nothing is
 * cancelled yet: Save as in the question that follows cancels them once a folder is chosen. When the jobs end
 * while it is up it says so, and still waits for the answer. A job that starts meanwhile is asked about next, before
 * anything is cancelled.
 */
export function SwitchWithJobsDialog({ pending, onChoose }: { pending: PendingSwitch; onChoose: (proceed: boolean) => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);
  const ended = pending.jobs === 0;
  const jobs = pending.jobs === 1 ? "1 job is" : `${pending.jobs} jobs are`;
  return (
    <dialog ref={ref} aria-labelledby="switch-jobs-title" data-testid="switch-with-jobs"
      onCancel={(event) => { event.preventDefault(); onChoose(false); }}>
      <h2 id="switch-jobs-title">{ended ? "The jobs have ended" : `${jobs} still queued or running`}</h2>
      {pending.changed ? (
        <p data-testid="switch-jobs-changed">Jobs started since you were asked. Nothing was cancelled or saved.</p>
      ) : null}
      <p className="muted">
        {ended ? `${ACTION[pending.kind]} cancels nothing now.` : `${ACTION[pending.kind]} cancels ${pending.jobs === 1 ? "it" : "them"}. Results already finished stay in this project.`}
      </p>
      <div className="row">
        <button type="button" onClick={() => onChoose(true)}>{ended ? "Continue" : "Cancel jobs and continue"}</button>
        <button type="button" className="primary" autoFocus onClick={() => onChoose(false)}>Go back</button>
      </div>
    </dialog>
  );
}
