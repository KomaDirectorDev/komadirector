/**
 * Plugin status: every registered plugin with its state, plugins that failed to load, and a
 * health check. "Offline" means the core cannot reach a process or remote plugin right now.
 */
import { call } from "@komadirector/core-client";
import { useMemo, useState } from "react";
import { useUi } from "../state/ui.ts";
import { useCoreClient } from "../core/CoreContext.tsx";
import { type PluginHealth, usePluginHealth, usePlugins } from "../core/queries.ts";
import { type Plugin, pluginState } from "./model.ts";
import { ModelLicence } from "./ModelLicence.tsx";
import { SettingsForm } from "./SettingsForm.tsx";
import { normalizeSettingsSchema, pruneHiddenValues, type SettingsIssue } from "./settingsSchema.ts";
import { settingsSchemaSignature } from "../workspaces/fill/workflow-model.ts";

export function PluginPanel({ onClose }: { onClose: () => void }) {
  const plugins = usePlugins();
  const check = usePluginHealth();
  const [health, setHealth] = useState<Record<string, PluginHealth>>({});
  const view = plugins.data;
  const checkAll = () => {
    if (!view) return;
    check.mutate(
      view.plugins.map((p) => p.id),
      { onSuccess: (result) => setHealth((h) => ({ ...h, ...result })) },
    );
  };
  return (
    <aside className="drawer" aria-label="Plugins" data-testid="plugin-panel">
      <header className="drawer-head">
        <h2>Plugins</h2>
        <span className="spacer" />
        <button type="button" data-testid="plugins-check" disabled={!view || check.isPending} onClick={checkAll}>
          {check.isPending ? "Checking…" : "Check health"}
        </button>
        <button type="button" aria-label="Close" onClick={onClose}>
          ✕
        </button>
      </header>
      {check.error ? <p className="banner error">{check.error.message}</p> : null}
      {plugins.isPending ? <p className="muted pad">Loading…</p> : null}
      {plugins.error ? <p className="error pad">{plugins.error.message}</p> : null}
      {view && view.plugins.length === 0 ? <p className="muted pad">No plugins are installed.</p> : null}
      <ul className="plugins">
        {view?.plugins.map((p) => <PluginRow key={p.id} plugin={p} health={health[p.id]} />)}
      </ul>
      {view && view.problems.length > 0 ? (
        <>
          <h3 className="drawer-sub">Failed to load</h3>
          <ul className="plugins">
            {view.problems.map((p) => (
              <li key={p.origin} className="plugin broken" data-testid="plugin-problem">
                <b>{p.origin}</b>
                <pre>{p.error}</pre>
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </aside>
  );
}

function PluginRow({ plugin, health }: { plugin: Plugin; health: PluginHealth | undefined }) {
  const client = useCoreClient();
  const state = pluginState(plugin);
  const normalized = useMemo(
    () => normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities),
    [plugin.settingsSchema, plugin.capabilities],
  );
  const [open, setOpen] = useState(false);
  const draftKey = useMemo(() => settingsSchemaSignature(plugin), [plugin]);
  const draft = useUi((s) => s.pluginSettingsDrafts.get(draftKey));
  const setDraft = useUi((s) => s.setPluginSettingsDraft);
  const openTrustDialog = useUi((s) => s.openTrustDialog);
  const values = useMemo(
    () => pruneHiddenValues(draft ?? plugin.defaultSettings ?? {}, normalized.hiddenFields),
    [draft, plugin.defaultSettings, normalized.hiddenFields],
  );
  const [issues, setIssues] = useState<readonly SettingsIssue[]>([]);
  const [validMessage, setValidMessage] = useState<string | null>(null);
  const [validating, setValidating] = useState(false);

  const toggleSettings = () => setOpen(!open);

  const handleChange = (next: Record<string, unknown>) => {
    setDraft(draftKey, next);
    setIssues([]);
    setValidMessage(null);
  };

  const validate = async () => {
    setValidating(true);
    setIssues([]);
    setValidMessage(null);
    try {
      const result = await call(
        client.api.POST("/plugins/{plugin_id}/settings/validate", {
          params: { path: { plugin_id: plugin.id } },
          body: pruneHiddenValues(values, normalized.hiddenFields),
        }),
      );
      if (result.ok) {
        setValidMessage("Valid");
      } else {
        setIssues(result.issues);
      }
    } catch (error) {
      setIssues([{ loc: [], message: error instanceof Error ? error.message : String(error), type: "error" }]);
    } finally {
      setValidating(false);
    }
  };

  return (
    <li className={`plugin ${state}`} data-testid="plugin" data-plugin-id={plugin.id} data-state={state}>
      <span className={`dot ${state === "ready" ? "ok" : "bad"}`} />
      <b>{plugin.id}</b>
      <span className="muted">@{plugin.version}</span>
      {plugin.overridesBase ? (
        <button
          type="button"
          className={`mini ${plugin.projectTrusted === false ? "warn-btn" : ""}`}
          data-testid="plugin-override-badge"
          title="Inspect and confirm this project-local workflow override"
          onClick={() => openTrustDialog(plugin.id)}
        >
          Project override{plugin.projectTrusted === false ? " · unconfirmed" : ""}
        </button>
      ) : plugin.source === "project" && plugin.workflowEditable ? (
        <button
          type="button"
          className={`mini ${plugin.projectTrusted === false ? "warn-btn" : ""}`}
          data-testid="plugin-project-badge"
          title="Inspect and confirm this project-local workflow pack"
          onClick={() => openTrustDialog(plugin.id)}
        >
          Project pack{plugin.projectTrusted === false ? " · unconfirmed" : ""}
        </button>
      ) : null}
      <span className="spacer" />
      <span className="muted">
        {plugin.runner}
        {plugin.runner === "process" ? (plugin.loaded ? " · loaded" : " · not loaded") : ""}
      </span>
      {state === "ready" ? (
        <button type="button" data-testid="plugin-settings-toggle" aria-expanded={open} onClick={toggleSettings}>
          Settings
        </button>
      ) : null}
      {plugin.unavailableReason ? (
        <span className="plugin-note error" data-testid="plugin-reason">
          Offline: {plugin.unavailableReason}
        </span>
      ) : null}
      {health ? (
        <span className={`plugin-note ${health.status === "ok" ? "muted" : "error"}`} data-testid="plugin-health">
          Health: {health.status}
          {health.message ? ` — ${health.message}` : ""}
        </span>
      ) : null}
      {plugin.credentials.length > 0 ? (
        <span className="plugin-note muted" data-testid="plugin-credentials">
          Receives credentials: {plugin.credentials.join(", ")}
        </span>
      ) : null}
      <ModelLicence licence={plugin.modelLicence} className="plugin-note muted" />
      {state === "ready" && open ? (
        <div className="plugin-settings">
          <SettingsForm
            plugin={plugin}
            value={values}
            onChange={handleChange}
            issues={issues}
            onValidate={() => void validate()}
            validating={validating}
            validMessage={validMessage}
            showActions
          />
        </div>
      ) : null}
    </li>
  );
}
