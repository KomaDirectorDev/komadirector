/**
 * Why the chosen plugin cannot run, and the way to Settings › Connections, where API keys and server
 * addresses are set. The core reports a missing key or a stopped server as `unavailableReason`
 * so the user learns it before pressing Generate or Render, not after a failed job.
 */
import { useUi } from "../state/ui.ts";

export function PluginUnavailable({ reason, alert = false }: { reason: string; alert?: boolean }) {
  const requestSettings = useUi((s) => s.requestSettings);
  return (
    <p className={alert ? "error" : "muted meta-line"} role={alert ? "alert" : undefined} data-testid="plugin-unavailable">
      {reason}{" "}
      <button type="button" data-testid="open-connections" onClick={() => requestSettings("connections")}>
        Settings › Connections
      </button>
    </p>
  );
}
