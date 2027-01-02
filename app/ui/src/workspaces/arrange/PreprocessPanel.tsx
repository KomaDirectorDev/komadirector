import { useMemo, useState } from "react";
import { type Cut, useJobs, useOpeningNow, usePlugins, useProjectActions, useShownOpening } from "../../core/queries.ts";
import { SettingsForm } from "../../plugins/SettingsForm.tsx";
import { missingPluginText, type Plugin } from "../../plugins/model.ts";
import { normalizeSettingsSchema, pruneHiddenValues, shownSettings } from "../../plugins/settingsSchema.ts";
import { useTrustQuestion } from "../../plugins/useTrustQuestion.ts";
import { useDefaultPlugin } from "../../settings/useDefaultPlugin.ts";
import { preferredPlugin } from "../fill/model.ts";
import {
  addStep,
  isCutPreprocessRunning,
  latestCutPreprocessError,
  moveStep,
  removeStep,
  saveStepSettings,
  stepStatus,
  toggleStep,
  updateStepSettings,
} from "./preprocess.ts";

function defaultSettingsOf(plugin: Plugin | undefined): Record<string, unknown> {
  if (!plugin) return {};
  const normalized = normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities);
  return pruneHiddenValues((plugin.defaultSettings ?? {}) as Record<string, unknown>, normalized.hiddenFields);
}

/**
 * Saves the settings of a step whose plugin reads key variables. The names in a project that came from
 * someone else are not used before the user did this, so it lists each one that saving would allow.
 */
function SaveKeyNames({ plugin, settings, disabled, onSave }: {
  plugin: Plugin;
  settings: Record<string, unknown>;
  disabled: boolean;
  onSave(settings: Record<string, unknown>): void;
}) {
  const normalized = useMemo(() => normalizeSettingsSchema(plugin.settingsSchema, plugin.capabilities), [plugin]);
  if (!normalized.unlistedMayNameEnvVar) return null;
  const shown = shownSettings(settings, normalized);
  const names = normalized.envVarSettings.filter((name) => shown[name] !== undefined && shown[name] !== null);
  return (
    <div className="preprocess-key-names">
      <p className="muted">
        Save settings to let {plugin.id} read the environment variables named here on this computer:
      </p>
      <ul data-testid="preprocess-key-names">
        {names.map((name) => (
          <li key={name}>
            {name}: <code dir="ltr">{JSON.stringify(shown[name])}</code>
          </li>
        ))}
      </ul>
      <button type="button" data-testid="preprocess-save-settings" disabled={disabled} onClick={() => onSave(shown)}>
        Save settings
      </button>
    </div>
  );
}

/**
 * Per-cut preprocessing pipeline editor in Arrange (FR-11).
 * Originals in `cuts/` are preserved; step results are written to `derived/`.
 */
export function PreprocessPanel({
  cut,
  showSource,
  onToggleSource,
}: {
  cut: Cut;
  showSource: boolean;
  onToggleSource(): void;
}) {
  const pluginsQuery = usePlugins();
  const jobsQuery = useJobs();
  const actions = useProjectActions();
  // Changes name the opening rendered when the user acts.
  const opening = useShownOpening();
  const openingNow = useOpeningNow();
  const trust = useTrustQuestion();

  const preprocessPlugins = useMemo(
    () => (pluginsQuery.data?.plugins ?? []).filter((p) => p.role === "preprocess"),
    [pluginsQuery.data],
  );
  const pluginById = useMemo(
    () => new Map(preprocessPlugins.map((p) => [p.id, p])),
    [preprocessPlugins],
  );

  const [selectedPluginId, setSelectedPluginId] = useState<string>("");
  const defaultPreprocess = useDefaultPlugin("preprocess");
  const [expandedStepId, setExpandedStepId] = useState<string | null>(null);

  const effectivePluginId =
    selectedPluginId && pluginById.has(selectedPluginId)
      ? selectedPluginId
      : (preferredPlugin(preprocessPlugins, "preprocess", [], defaultPreprocess)?.id ?? "");

  const jobs = jobsQuery.data?.jobs ?? [];
  const running = isCutPreprocessRunning(jobs, cut.id) || actions.runCutPreprocess.isPending;
  const steps = cut.preprocess;
  const enabledCount = steps.filter((s) => s.enabled).length;
  const runError = actions.runCutPreprocess.error;
  const errorMessage =
    actions.setCutPreprocess.error?.message ??
    (trust.answered(runError) ? undefined : runError?.message) ??
    latestCutPreprocessError(jobs, cut.id);

  const commitSteps = (nextSteps: ReturnType<typeof addStep>) => {
    actions.setCutPreprocess.mutate({ opening, cutId: cut.id, steps: nextSteps });
  };

  const run = () => {
    actions.runCutPreprocess.mutate(
      { opening, cutId: cut.id, useCache: true },
      {
        onError: (err) => {
          // The core checks the steps in their order, so it refused the first one that is not confirmed.
          const refused = steps.find((s) => s.enabled && pluginById.get(s.pluginId)?.projectTrusted === false);
          if (refused && openingNow() === opening) trust.ask(err, refused.pluginId);
        },
      },
    );
  };

  const saveSettings = (index: number, settings: Record<string, unknown>) => {
    actions.setCutPreprocess.mutate(
      { opening, cutId: cut.id, steps: saveStepSettings(steps, index, settings) },
      { onSuccess: () => actions.runCutPreprocess.reset() }, // a refusal because of these names is answered
    );
  };

  const handleAdd = () => {
    if (!effectivePluginId) return;
    const plugin = pluginById.get(effectivePluginId);
    commitSteps(addStep(steps, effectivePluginId, defaultSettingsOf(plugin)));
  };

  return (
    <section className="preprocess-panel" data-testid="preprocess-panel">
      <div className="preprocess-head">
        <h4>Preprocessing</h4>
        <span className="muted">source kept intact</span>
      </div>

      {steps.length === 0 ? (
        <p className="muted preprocess-empty" data-testid="preprocess-empty">
          No steps yet. Add a preprocess plugin to run on this cut.
        </p>
      ) : (
        <ol className="preprocess-steps" data-testid="preprocess-steps">
          {steps.map((step, index) => {
            const plugin = pluginById.get(step.pluginId);
            const status = stepStatus(step, jobs, cut.id);
            const expanded = expandedStepId === step.id;
            return (
              <li
                key={step.id}
                className={`preprocess-step${step.enabled ? "" : " disabled"}`}
                data-testid="preprocess-step"
                data-step-id={step.id}
                data-plugin-id={step.pluginId}
              >
                <div className="preprocess-step-row">
                  <label className="preprocess-step-label">
                    <input
                      type="checkbox"
                      data-testid="preprocess-step-enabled"
                      checked={step.enabled}
                      disabled={running}
                      onChange={(e) => commitSteps(toggleStep(steps, index, e.target.checked))}
                    />
                    <span className="preprocess-step-name">{step.pluginId}</span>
                  </label>
                  <span className={`pill ${status.tone}`} data-testid="preprocess-step-status">
                    {status.label}
                  </span>
                </div>
                <div className="preprocess-step-controls">
                  <button
                    type="button"
                    data-testid="preprocess-step-up"
                    aria-label={`Move ${step.pluginId} up`}
                    disabled={running || index === 0}
                    onClick={() => commitSteps(moveStep(steps, index, index - 1))}
                  >
                    ↑
                  </button>
                  <button
                    type="button"
                    data-testid="preprocess-step-down"
                    aria-label={`Move ${step.pluginId} down`}
                    disabled={running || index === steps.length - 1}
                    onClick={() => commitSteps(moveStep(steps, index, index + 1))}
                  >
                    ↓
                  </button>
                  {plugin ? (
                    <button
                      type="button"
                      data-testid="preprocess-step-settings"
                      aria-expanded={expanded}
                      onClick={() => setExpandedStepId(expanded ? null : step.id)}
                    >
                      Settings
                    </button>
                  ) : null}
                  <button
                    type="button"
                    data-testid="preprocess-step-remove"
                    aria-label={`Remove ${step.pluginId}`}
                    disabled={running}
                    onClick={() => {
                      if (expanded) setExpandedStepId(null);
                      commitSteps(removeStep(steps, index));
                    }}
                  >
                    ×
                  </button>
                </div>
                {expanded && plugin ? (
                  <div className="preprocess-step-form" data-testid="preprocess-step-form">
                    <SettingsForm
                      plugin={plugin}
                      value={step.settings}
                      disabled={running}
                      onChange={(next) => commitSteps(updateStepSettings(steps, index, next))}
                    />
                    <SaveKeyNames
                      plugin={plugin}
                      settings={step.settings}
                      disabled={running || actions.setCutPreprocess.isPending}
                      onSave={(settings) => saveSettings(index, settings)}
                    />
                  </div>
                ) : null}
              </li>
            );
          })}
        </ol>
      )}

      <div className="preprocess-add">
        <select
          data-testid="preprocess-plugin-select"
          aria-label="Preprocess plugin"
          value={effectivePluginId}
          disabled={preprocessPlugins.length === 0 || running}
          onChange={(e) => setSelectedPluginId(e.target.value)}
        >
          {preprocessPlugins.length === 0 ? (
            <option value="">{missingPluginText(pluginsQuery, "No preprocess plugins")}</option>
          ) : (
            preprocessPlugins.map((p) => (
              <option key={p.id} value={p.id}>
                {p.id}
              </option>
            ))
          )}
        </select>
        <button
          type="button"
          data-testid="preprocess-add-step"
          disabled={!effectivePluginId || running}
          onClick={handleAdd}
        >
          + Add step
        </button>
      </div>

      <div className="row preprocess-actions">
        <button
          type="button"
          className="primary"
          data-testid="preprocess-run"
          disabled={running || enabledCount === 0}
          onClick={run}
        >
          {running ? "Running…" : "Run"}
        </button>
        <button
          type="button"
          data-testid="preprocess-toggle-view"
          aria-pressed={showSource}
          disabled={cut.derived === null}
          onClick={onToggleSource}
        >
          Source ⇄ result
        </button>
      </div>

      {errorMessage ? (
        <p className="error" data-testid="preprocess-error">
          {errorMessage}
        </p>
      ) : null}
    </section>
  );
}
