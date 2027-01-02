/** Auto-generated plugin settings form from JSON Schema. */
import Form from "@rjsf/core";
import { useMemo } from "react";
import type { Plugin } from "./model.ts";
import { settingsValidator } from "./validator.ts";
import { issuesToExtraErrors, normalizeSettingsSchema, pruneHiddenValues, type SettingsIssue } from "./settingsSchema.ts";
import "./settings-form.css";

export interface SettingsFormProps {
  plugin: Plugin;
  value: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
  issues?: readonly SettingsIssue[] | undefined;
  onValidate?: (() => void) | undefined;
  validating?: boolean | undefined;
  validMessage?: string | null | undefined;
  disabled?: boolean | undefined;
  showActions?: boolean | undefined;
}

/** Renders a plugin's JSON Schema settings using `@rjsf/core` with capability gating and env-var hints. */
export function SettingsForm({
  plugin,
  value,
  onChange,
  issues,
  onValidate,
  validating,
  validMessage,
  disabled,
  showActions,
}: SettingsFormProps) {
  const normalized = useMemo(
    () => normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities),
    [plugin.settingsSchema, plugin.capabilities],
  );
  const extraErrors = useMemo(() => issuesToExtraErrors(issues ?? []), [issues]);
  const hasVisibleProperties =
    Object.keys((normalized.schema.properties as Record<string, unknown> | undefined) ?? {}).length > 0;
  const schemaKey = useMemo(
    () => JSON.stringify([plugin.id, plugin.version, normalized.schema]),
    [plugin.id, plugin.version, normalized.schema],
  );
  const idPrefix = `plugin-settings-${plugin.id.replace(/[^a-zA-Z0-9_-]/g, "_")}`;

  const resetDefaults = () => {
    const defaults = (plugin.defaultSettings ?? {}) as Record<string, unknown>;
    onChange(pruneHiddenValues(defaults, normalized.hiddenFields));
  };

  return (
    <div className="settings-form" data-testid="settings-form">
      {normalized.envVarSettings.length > 0 ? (
        <p className="settings-hint" data-testid="env-var-hint">
          Enter environment variable names only — never paste API keys or secrets.
        </p>
      ) : null}
      {hasVisibleProperties ? (
        <Form
          key={schemaKey}
          className="settings-rjsf"
          schema={normalized.schema}
          uiSchema={normalized.uiSchema}
          validator={settingsValidator}
          formData={value}
          extraErrors={extraErrors}
          showErrorList={false}
          liveValidate={false}
          disabled={Boolean(disabled)}
          idPrefix={idPrefix}
          tagName="div"
          onChange={(e) => onChange((e.formData ?? {}) as Record<string, unknown>)}
        >
          <></>
        </Form>
      ) : (
        <p className="muted settings-empty" data-testid="settings-empty">
          No configurable settings for this plugin.
        </p>
      )}
      {issues && issues.length > 0 ? (
        <div className="settings-errors" role="alert" data-testid="settings-errors">
          <ul>
            {issues.map((issue, index) => (
              <li key={`${issue.loc.join(".")}-${issue.type}-${index}`}>
                {issue.loc.length > 0 ? <strong>{issue.loc.join(".")}: </strong> : null}
                {issue.message}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {validMessage && (!issues || issues.length === 0) ? (
        <p className="settings-valid" data-testid="settings-valid">
          {validMessage}
        </p>
      ) : null}
      {showActions ? (
        <div className="settings-actions">
          <button type="button" data-testid="settings-reset" disabled={Boolean(disabled || validating)} onClick={resetDefaults}>
            Reset defaults
          </button>
          {onValidate ? (
            <button
              type="button"
              data-testid="plugin-settings-validate"
              disabled={Boolean(disabled || validating)}
              onClick={onValidate}
            >
              {validating ? "Validating…" : "Validate"}
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
