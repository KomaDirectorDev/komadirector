/**
 * Settings → Default plugins: the plugin each role starts with in the workspaces. An app (user)
 * setting per role (`plugins.default.<role>`), never a project value. "Auto" keeps the built-in order;
 * a chosen plugin that is gone or unavailable falls back to Auto and the row says why. A plugin the
 * author picks in a workspace still wins over the default.
 */
import { useState } from "react";
import { usePlugins, useSettings, useSettingsWrite } from "../core/queries.ts";
import { missingPluginText } from "../plugins/model.ts";
import {
  DEFAULT_PLUGIN_ROLES, ROLE_LABELS, type Role, defaultPluginKey, defaultPluginStatus, isDefaultPluginId,
} from "./model.ts";
import { StatusBadge } from "./parts.tsx";

/** The Default plugins section of the Settings dialog: one row per role, saved together. */
export function DefaultPluginsSection() {
  const pluginsQuery = usePlugins();
  const plugins = pluginsQuery.data?.plugins ?? [];
  const settings = useSettings().data;
  const write = useSettingsWrite();
  const [drafts, setDrafts] = useState<Partial<Record<Role, string | null>>>({});
  const [note, setNote] = useState<string | null>(null);

  const stored = (role: Role): string | null => {
    const value = settings?.values[defaultPluginKey(role)];
    return isDefaultPluginId(value) ? value : null;
  };
  const changes = DEFAULT_PLUGIN_ROLES.flatMap((role) => {
    const draft = drafts[role];
    return draft !== undefined && draft !== stored(role) ? [[defaultPluginKey(role), draft] as [string, string | null]] : [];
  });

  const save = () => {
    setNote(null);
    write.mutate(changes, {
      onSuccess: () => {
        setDrafts({});
        setNote("Saved. Workspaces start with these plugins.");
      },
    });
  };

  return (
    <section aria-labelledby="settings-plugins-title" className="settings-section" data-testid="settings-default-plugins">
      <h3 id="settings-plugins-title">Default plugins</h3>
      <p className="muted">
        The plugin each role starts with in the workspaces. Auto picks a ready plugin in the built-in order. A plugin you pick in a workspace still wins.
      </p>
      <table className="settings-roles">
        <thead>
          <tr><th scope="col">Role</th><th scope="col">Default plugin</th><th scope="col">State</th></tr>
        </thead>
        <tbody>
          {DEFAULT_PLUGIN_ROLES.map((role) => {
            const ofRole = plugins.filter((p) => p.role === role);
            const value = drafts[role] !== undefined ? drafts[role] : stored(role);
            const status = defaultPluginStatus(plugins, role, value);
            const id = `default-plugin-${role}`;
            const autoLabel = status.kind === "auto"
              ? `Auto${status.plugin ? ` (${status.plugin.id})` : ""}`
              : "Auto";
            return (
              <tr key={role} data-testid={id} data-state={pluginsQuery.data ? status.kind : "unknown"}>
                <th scope="row"><label htmlFor={id}>{ROLE_LABELS[role]} <span className="muted">({role})</span></label></th>
                <td>
                  <select id={id} value={value ?? ""} data-testid={`${id}-select`}
                    onChange={(e) => { setDrafts((d) => ({ ...d, [role]: e.target.value || null })); setNote(null); }}>
                    <option value="">{autoLabel}</option>
                    {ofRole.map((p) => (
                      <option key={p.id} value={p.id}>{p.id}{p.unavailableReason === null ? "" : " (not available)"}</option>
                    ))}
                    {value && !ofRole.some((p) => p.id === value) ? <option value={value}>{value}{pluginsQuery.data ? " (not installed)" : ""}</option> : null}
                  </select>
                </td>
                <td>
                  {!pluginsQuery.data ? (
                    <StatusBadge kind="none">{missingPluginText(pluginsQuery, "No plugin")}</StatusBadge>
                  ) : status.kind === "unavailable" ? (
                    <span className="error" data-testid={`${id}-reason`}>
                      Not used: {status.reason}. Auto{status.fallback ? ` (${status.fallback.id})` : ""} is used instead.
                    </span>
                  ) : status.kind === "ready" || (status.plugin && status.plugin.unavailableReason === null) ? (
                    <StatusBadge kind="ok">Ready</StatusBadge>
                  ) : ofRole.length === 0 ? (
                    <StatusBadge kind="none">No plugin</StatusBadge>
                  ) : (
                    <StatusBadge kind="none">None ready</StatusBadge>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <div className="settings-actions">
        {write.error ? <span className="error" role="alert">{write.error.message}</span> : null}
        {note ? <span className="muted" role="status" data-testid="default-plugins-saved">{note}</span> : null}
        <button type="button" className="primary" data-testid="default-plugins-save" disabled={changes.length === 0 || write.isPending} onClick={save}>
          {write.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </section>
  );
}
