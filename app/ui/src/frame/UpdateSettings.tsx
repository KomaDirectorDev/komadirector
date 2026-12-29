import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useSetting, useShownOpening } from "../core/queries.ts";
import { getShell, type UpdateStatus, UPDATE_CHECK_ON_LAUNCH } from "../shell/index.ts";
import { hasProjectDrafts } from "../state/projectDrafts.ts";
import { keptTextStopsRestart } from "./saveCheck.ts";

export function useUpdateStatus(): UpdateStatus | null {
  const [status, setStatus] = useState<UpdateStatus | null>(null);
  useEffect(() => {
    const shell = getShell();
    let readSnapshot = true;
    const unsubscribe = shell.listen("update.status", (next) => {
      readSnapshot = false;
      setStatus(next);
    });
    void shell.invoke("update.status").then((current) => {
      if (readSnapshot) setStatus(current);
    }).catch(() => undefined);
    return () => { readSnapshot = false; unsubscribe(); };
  }, []);
  return status;
}

const isBoolean = (value: unknown): value is boolean => typeof value === "boolean";

/** Update settings and the restart prompt; a restart names the opening shown when the user confirmed it. */
export function UpdateSettings({ status, onRestartRequest }: {
  status: UpdateStatus;
  onRestartRequest: (pending: boolean) => void;
}) {
  const [onLaunch, setOnLaunch, preference] = useSetting(UPDATE_CHECK_ON_LAUNCH, true, isBoolean);
  const [requestError, setRequestError] = useState<string | null>(null);
  const queryClient = useQueryClient();
  // The opening shown when the user confirms: the restart is refused if another one is open by then.
  const opening = useShownOpening();
  const { state, version, message } = status;
  const busy = state === "checking" || state === "downloading" || state === "installing";

  async function run(): Promise<void> {
    setRequestError(null);
    try {
      const shell = getShell();
      if (state === "available") await shell.invoke("update.download");
      else if (state === "downloaded") {
        const hasUnsavedChanges = hasProjectDrafts() || queryClient.isMutating() > 0;
        // The shell cannot name text kept for another project, so the page refuses for it.
        const refusal = keptTextStopsRestart(hasUnsavedChanges);
        if (refusal !== null) {
          console.info("update: restart refused, text is kept for a project that is not open");
          setRequestError(refusal);
          return;
        }
        onRestartRequest(true);
        await shell.invoke("update.apply", { hasUnsavedChanges, opening });
      } else await shell.invoke("update.check");
    } catch (error) {
      setRequestError(error instanceof Error ? error.message : "Could not complete the update request.");
    } finally {
      if (state === "downloaded") onRestartRequest(false);
    }
  }

  return (
    <section aria-label="Desktop updates" className="settings-fields">
      <label className="settings-row">
        <span>Check for updates on launch</span>
        <input type="checkbox" checked={onLaunch} disabled={preference.pending || state === "installing"}
          onChange={(event) => setOnLaunch(event.target.checked)} />
      </label>
      {preference.error ? <p className="error" role="alert">Could not save the update preference.</p> : null}
      <div className="settings-row">
        <span role="status">
          {state === "none" ? "Up to date" : version ? `Version ${version}` : "Desktop updates"}
        </span>
        <button type="button" disabled={busy} onClick={() => void run()}>
          {state === "available" ? "Download update" : state === "downloaded" ? "Restart and install" :
            state === "checking" ? "Checking…" : state === "downloading" ? "Downloading…" :
              state === "installing" ? "Restarting…" : "Check for updates"}
        </button>
      </div>
      {requestError || message ? <p className="error" role="alert">{requestError ?? message}</p> : null}
    </section>
  );
}
