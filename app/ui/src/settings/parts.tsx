/** Small pieces the settings sections share: a status badge and a plugin health check. */
import { useState } from "react";
import { usePluginHealth } from "../core/queries.ts";
import { describeCheck } from "./model.ts";

export type BadgeKind = "ok" | "none" | "env" | "error";

export function StatusBadge({ kind, children, testId }: { kind: BadgeKind; children: string; testId?: string }) {
  return <span className={`settings-badge ${kind}`} data-testid={testId} data-kind={kind}>{children}</span>;
}

/**
 * "Check connection": runs the health check of `pluginIds` (`/plugins/{id}/health`) and shows the plugin
 * names with the result. While `waiting` says why the plugins are not known, it shows that and cannot be pressed.
 */
export function HealthCheck({ pluginIds, label = "Check connection", waiting = null, testId }: {
  pluginIds: readonly string[];
  waiting?: string | null;
  label?: string;
  testId: string;
}) {
  const check = usePluginHealth();
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const run = () => {
    setResult(null);
    check.mutate([...pluginIds], {
      onSuccess: (health) => setResult(describeCheck(pluginIds.map((id) => [id, health[id]!] as const))),
      onError: (error) => setResult({ ok: false, text: error.message }),
    });
  };
  return (
    <div className="settings-check">
      <button type="button" data-testid={`${testId}-check`} disabled={check.isPending || waiting !== null} onClick={run}>
        {check.isPending ? "Checking…" : label}
      </button>
      {waiting !== null ? <span className="muted">{waiting}</span> : result ? (
        <span role="status" className={result.ok ? "ok-text" : "error"} data-testid={`${testId}-result`}>{result.text}</span>
      ) : null}
    </div>
  );
}
