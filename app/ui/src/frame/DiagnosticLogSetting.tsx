import { useEffect, useState } from "react";
import { useSetting, useSettings } from "../core/queries.ts";
import { getShell } from "../shell/index.ts";
import { shellNeedsRecheck, showDiagnosticWarning } from "./diagnosticLog.ts";

/** The app setting the core and the shell read (docs/logging.md). */
export const DIAGNOSTIC_LOG_SETTING = "logging.diagnostic";
/** The environment variable that overrides the setting for the shell, the core and their children. */
export const DIAGNOSTIC_LOG_ENV = "KOMADIRECTOR_LOG_DIAGNOSTIC";
/** How long to wait before asking the shell again while its mode is unknown or differs from the core's. */
const SHELL_RECHECK_MS = 1_000;

const isBoolean = (value: unknown): value is boolean => typeof value === "boolean";

/**
 * Diagnostic logging: off by default. While on, the logs also keep raw output from plugins,
 * agents, the render process and the UI console, still passed through redaction.
 *
 * Shows the mode in effect, which the core reports (`diagnosticLogging` in `/settings`): when
 * `KOMADIRECTOR_LOG_DIAGNOSTIC` decides it, the checkbox shows that value, is locked and says so.
 * The warning stays up until the core reports the mode off and the shell confirms it writes without
 * raw text (`log.mode`, which reads the setting again at once). The shell is asked on mount too, so
 * a panel opened after View › Reload shows the unconfirmed state, with the warning, until the shell
 * answers: it is never cleared by a click or a fresh mount alone (`showDiagnosticWarning`).
 */
export function DiagnosticLogSetting() {
  const [preferred, setPreferred, preference] = useSetting(DIAGNOSTIC_LOG_SETTING, false, isBoolean);
  const settings = useSettings();
  const effective = settings.data?.diagnosticLogging;
  const overridden = effective?.source === "environment";
  const on = overridden ? effective.on : preferred;
  const [shellOn, setShellOn] = useState<boolean | undefined>(undefined);
  const [recheck, setRecheck] = useState(0);

  // Ask the shell once the write is done and the core's mode is known (after the core: the shell
  // reads the setting the core stored), on mount and after every change. Asked again until it
  // reports the same mode as the core.
  const settingsUpdatedAt = settings.dataUpdatedAt;
  const coreOn = effective?.on;
  useEffect(() => {
    if (preference.pending || coreOn === undefined) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const again = () => {
      timer = setTimeout(() => setRecheck((n) => n + 1), SHELL_RECHECK_MS);
    };
    getShell()
      .invoke("log.mode")
      .then(({ diagnostic }) => {
        if (!live) return;
        setShellOn(diagnostic);
        if (shellNeedsRecheck(coreOn, diagnostic)) again();
      })
      .catch(() => {
        if (!live) return;
        setShellOn(undefined);
        again();
      });
    return () => {
      live = false;
      if (timer) clearTimeout(timer);
    };
  }, [preference.pending, coreOn, settingsUpdatedAt, recheck]);

  const warn = showDiagnosticWarning({ checked: on, coreOn, shellOn });
  return (
    <section aria-label="Diagnostic logging" className="settings-fields">
      <label className="settings-row">
        <span>Diagnostic logging</span>
        <input type="checkbox" data-testid="diagnostic-log-setting" checked={on} disabled={preference.pending || overridden}
          onChange={(event) => {
            setShellOn(undefined);
            setPreferred(event.target.checked);
          }} />
      </label>
      {overridden ? (
        <p className="muted" data-testid="diagnostic-log-override">
          Set to {on ? "on" : "off"} by the {DIAGNOSTIC_LOG_ENV} environment variable; this setting has no effect while it is set.
        </p>
      ) : null}
      {warn ? (
        <p className="error" role="alert" data-testid="diagnostic-log-warning">
          {on
            ? "Diagnostic logging is on. The log files may now contain private data or credentials from plugins, agents and services. Turn it off when you are done, and check the files before sharing them."
            : "Diagnostic logging is off here, but the app has not confirmed yet that it stopped keeping raw output: until it does, the log files may still receive private data or credentials."}
        </p>
      ) : (
        <p className="muted">
          Off: logs keep only what the app did and why something failed. Turn it on to also keep the raw
          output of plugins and agents when asked to by support.
        </p>
      )}
      {preference.error ? <p className="error" role="alert">Could not save the diagnostic logging preference.</p> : null}
    </section>
  );
}
