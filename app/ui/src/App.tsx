import { useState } from "react";
import { CoreContext } from "./core/CoreContext.tsx";
import { type CoreKey, coreKey } from "./core/coreLaunch.ts";
import { coreGateActions } from "./core/healthRetry.ts";
import { useCore } from "./core/useCore.ts";
import { GateClosing } from "./frame/GateClosing.tsx";
import { Workbench } from "./frame/Workbench.tsx";
import { getShell } from "./shell/index.ts";
import { uiLog } from "./shell/log.ts";

const log = uiLog("App");

/** Waits for a ready core (the shell launches it), then shows the workbench with a client for it. */
export function App() {
  const core = useCore();
  // A restart is under way: the button waits, so a second click never asks the core again.
  const [restarting, setRestarting] = useState(false);
  if (core.client && core.health && !("error" in core.health)) {
    const launch: CoreKey = coreKey(core.client);
    return (
      // A new core launch has a new launch key: remount everything below with fresh queries.
      <CoreContext.Provider value={core.client} key={launch}>
        <Workbench core={core} />
      </CoreContext.Provider>
    );
  }
  const health = core.health && "error" in core.health ? core.health.error : null;
  const { canReconnect, canRestart } = coreGateActions(core.status?.state, health);
  const restartCore = () => {
    if (restarting) return;
    log.info("core.restart-requested");
    setRestarting(true);
    // A recovery restart: the gate shows no project, so it names none (`null`).
    void getShell()
      .invoke("core.restart", null)
      .catch((error: unknown) => {
        log.warning("core.restart-failed", { error, message: error instanceof Error ? error.message : String(error) });
      })
      .finally(() => setRestarting(false));
  };
  return (
    <section className="empty-state" data-testid="core-gate">
      <h2>KomaDirector</h2>
      <p>You direct. AI draws the in-betweens.</p>
      <GateClosing />
      <p>
        Core: <span data-testid="core-state">{core.status?.state ?? "…"}</span>
      </p>
      {core.status?.message ? <pre data-testid="core-message">{core.status.message}</pre> : null}
      <p className={health ? "error" : "muted"}>
        Health: <span data-testid="core-health">{health ?? "…"}</span>
      </p>
      {canReconnect || canRestart ? (
        <div className="row">
          {canReconnect ? (
            <button type="button" data-testid="core-reconnect" onClick={core.reconnect}>
              Reconnect
            </button>
          ) : null}
          {canRestart ? (
            <button type="button" data-testid="core-restart" disabled={restarting} onClick={restartCore}>
              Restart core
            </button>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
