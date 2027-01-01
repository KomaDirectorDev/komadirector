/**
 * Settings → Connections: the Gemini API key and ComfyUI's server URL, token and workflow-pack
 * folder. Secrets go to the shell (`secrets.*`, stored encrypted and handed to the core in memory) and
 * are never shown back; the other values go to the core (`PUT /connections`). A real environment
 * variable wins and locks its field.
 */
import { useQueryClient } from "@tanstack/react-query";
import { type ReactNode, type RefObject, useEffect, useRef, useState } from "react";
import { useCoreClient } from "../core/CoreContext.tsx";
import { coreKey } from "../core/coreLaunch.ts";
import { keys, useConnections, useConnectionsUpdate, usePlugins } from "../core/queries.ts";
import { missingPluginText } from "../plugins/model.ts";
import { type SecretName as ShellSecretName, type SecretsStatus, getShell } from "../shell/index.ts";
import {
  COMFYUI_TOKEN, type ConnectionValue, GEMINI_KEY, SERVICES, type SecretName, type SecretState, type Service,
  connectionChanges, fieldText, secretState, servicePlugins,
} from "./model.ts";
import { askUntilAnswered } from "./secretsWatch.ts";
import { type BadgeKind, HealthCheck, StatusBadge } from "./parts.tsx";

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** Secret inputs are uncontrolled: React would mirror a controlled value into the `value` attribute. */
interface SecretInput {
  /** The field keeps its input also when a secret is stored (Replace was pressed, or text was typed before that was known). */
  editing: boolean;
  /** The input holds text (the text itself stays in the input element). */
  filled: boolean;
  error: string | null;
}

const IDLE: SecretInput = { editing: false, filled: false, error: null };

/** Restart core after a new workflow-pack folder. Held by the owner of the dialog, which can close before it is done. */
export interface CoreRestart {
  /** A new folder was saved and the core has not started again since. */
  needed: boolean;
  need: () => void;
  /**
   * Restarts the core once nothing on screen would be lost and no job cancelled without a word. `started`
   * runs when that is settled. Fails with the reason when the core did not restart.
   */
  run: (started: () => void) => Promise<unknown>;
}

/**
 * Settings > Connections: values and secrets for outside services. A new workflow-pack folder offers Restart
 * core, one restart at a time.
 */
export function ConnectionsSection({ coreRestart }: { coreRestart: CoreRestart }) {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const connections = useConnections();
  const update = useConnectionsUpdate();
  const pluginsQuery = usePlugins();
  const plugins = pluginsQuery.data?.plugins ?? [];
  const waiting = pluginsQuery.data ? null : missingPluginText(pluginsQuery, "");
  const saved = connections.data;

  const [shellSecrets, setShellSecrets] = useState<SecretsStatus | null>(null);
  const [shellError, setShellError] = useState<string | null>(null);
  const [asking, setAsking] = useState(true);
  const gotShellSecrets = (status: SecretsStatus) => {
    setAsking(false); // an answer still on its way is older than this one
    setShellSecrets(status);
    setShellError(null);
  };
  useEffect(() => {
    if (!asking) return undefined;
    return askUntilAnswered(() => getShell().invoke("secrets.status"), (status) => {
      setAsking(false);
      setShellSecrets(status);
      setShellError(null);
    }, (e) => setShellError(errorText(e)));
  }, [asking]);

  const geminiInput = useRef<HTMLInputElement>(null);
  const tokenInput = useRef<HTMLInputElement>(null);
  const inputRef = (name: SecretName) => (name === GEMINI_KEY ? geminiInput : tokenInput);
  const [secretInputs, setSecretInputs] = useState<Record<SecretName, SecretInput>>({ [GEMINI_KEY]: IDLE, [COMFYUI_TOKEN]: IDLE });
  const patchSecret = (name: SecretName, patch: Partial<SecretInput>) =>
    setSecretInputs((s) => ({ ...s, [name]: { ...s[name], ...patch } }));

  const [url, setUrl] = useState<string | null>(null);
  const [packs, setPacks] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedNote, setSavedNote] = useState<string | null>(null);
  const [restartState, setRestartState] = useState<string | null>(null);

  const states: Record<SecretName, SecretState> = {
    [GEMINI_KEY]: secretState(GEMINI_KEY, saved, shellSecrets?.secrets[GEMINI_KEY as ShellSecretName]?.set, shellError !== null),
    [COMFYUI_TOKEN]: secretState(COMFYUI_TOKEN, saved, shellSecrets?.secrets[COMFYUI_TOKEN as ShellSecretName]?.set, shellError !== null),
  };
  const valueChanges = connectionChanges(saved, {
    ...(url !== null && { comfyuiUrl: url }),
    ...(packs !== null && { comfyuiPacksDir: packs }),
  });
  // A secret field shows an input when nothing is known to be stored, or after Replace; never while a variable wins.
  const showsInput = (n: SecretName) => states[n].kind === "none" || states[n].kind === "unavailable" || (states[n].kind === "stored" && secretInputs[n].editing);
  const typedSecrets = (Object.keys(secretInputs) as SecretName[]).filter((n) => showsInput(n) && secretInputs[n].filled);
  const dirty = Object.keys(valueChanges).length > 0 || typedSecrets.length > 0;

  const refreshAfterSecrets = () => {
    // The core announces the hand-over (`connections.changed`); read again anyway in case it was missed.
    const core = coreKey(client);
    void queryClient.invalidateQueries({ queryKey: keys.connections(core) });
    void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
  };

  const save = async () => {
    setSaving(true);
    setSaveError(null);
    setSavedNote(null);
    let failed = false;
    if (Object.keys(valueChanges).length > 0) {
      try {
        await update.mutateAsync(valueChanges);
        if ("comfyuiPacksDir" in valueChanges) coreRestart.need();
        setUrl(null);
        setPacks(null);
      } catch (error) {
        failed = true;
        setSaveError(errorText(error));
      }
    }
    for (const name of typedSecrets) {
      const input = inputRef(name).current;
      const value = input?.value ?? "";
      try {
        const status = await getShell().invoke("secrets.set", { name: name as ShellSecretName, value });
        gotShellSecrets(status);
        patchSecret(name, IDLE);
      } catch (error) {
        failed = true;
        // A change saved by the shell whose hand-over failed still counts as stored ("Saved, but …").
        patchSecret(name, { error: errorText(error) });
        void getShell().invoke("secrets.status").then(gotShellSecrets).catch(() => undefined);
      }
    }
    if (typedSecrets.length > 0) refreshAfterSecrets();
    setSaving(false);
    if (!failed) setSavedNote("Saved. The next job uses the new values.");
  };

  const remove = async (name: SecretName) => {
    patchSecret(name, { error: null });
    setSavedNote(null);
    setRemoving(true);
    try {
      gotShellSecrets(await getShell().invoke("secrets.clear", { name: name as ShellSecretName }));
    } catch (error) {
      patchSecret(name, { error: errorText(error) });
    } finally {
      setRemoving(false);
    }
    refreshAfterSecrets();
  };

  const chooseFolder = async () => {
    try {
      const { paths } = await getShell().invoke("dialog.open", { kind: "directory", multiple: false });
      if (paths[0]) setPacks(paths[0]);
    } catch (error) {
      setSaveError(errorText(error));
    }
  };

  // One restart at a time: the button waits for it.
  const [restarting, setRestarting] = useState(false);
  const restartCore = async () => {
    if (restarting) return;
    setRestarting(true);
    setRestartState(null);
    try {
      await coreRestart.run(() => setRestartState("Restarting the core…"));
      setRestartState(null);
    } catch (error) {
      setRestartState(`Could not restart the core: ${errorText(error)}`);
    } finally {
      setRestarting(false);
    }
  };

  const secretProps = (name: SecretName, label: string) => ({
    name,
    label,
    state: states[name],
    input: secretInputs[name],
    available: shellSecrets?.available ?? true,
    inputRef: inputRef(name),
    busy: saving || removing,
    // `editing` keeps typed text on screen when the shell answers only now that it holds the secret.
    onInput: (filled: boolean) => patchSecret(name, { filled, error: null, ...(states[name].kind !== "stored" && { editing: filled }) }),
    onReplace: () => patchSecret(name, { editing: true, filled: false, error: null }),
    onCancel: () => patchSecret(name, IDLE),
    onRemove: () => void remove(name),
  });

  const gemini = SERVICES.find((s) => s.id === "gemini")!;
  const comfy = SERVICES.find((s) => s.id === "comfyui")!;
  const comfyValues = [saved?.comfyuiUrl, saved?.comfyuiPacksDir];
  const comfyBadge: [BadgeKind, string] =
    secretInputs[COMFYUI_TOKEN].error ? ["error", "Error"]
      : comfyValues.some((v) => v?.source === "env") || states[COMFYUI_TOKEN].kind === "env" ? ["env", "Environment variable"]
        : comfyValues.some((v) => v?.source === "stored") || states[COMFYUI_TOKEN].kind === "stored" ? ["ok", "Set"]
          : states[COMFYUI_TOKEN].kind === "unavailable" ? ["error", "Unavailable"] : ["none", "Defaults"];

  return (
    <section aria-labelledby="settings-connections-title" className="settings-section" data-testid="settings-connections">
      <h3 id="settings-connections-title">Connections</h3>
      <p className="muted">
        Values for reaching outside services. Secrets are stored encrypted on this computer and never in a project file.
      </p>
      {connections.error ? <p className="error" role="alert">{connections.error.message}</p> : null}
      {shellError ? <p className="error" role="alert">{shellError}</p> : null}
      {shellSecrets && !shellSecrets.available ? (
        <p className="settings-callout" data-testid="secrets-unavailable">
          This computer offers no encrypted storage, so keys and tokens cannot be saved here. Set them as environment variables instead.
        </p>
      ) : null}

      <ServiceCard service={gemini} plugins={servicePlugins(plugins, gemini).map((p) => p.id)} waiting={waiting}
        badge={secretBadge(states[GEMINI_KEY], secretInputs[GEMINI_KEY])}>
        <SecretField {...secretProps(GEMINI_KEY, "API key")} />
      </ServiceCard>

      <ServiceCard service={comfy} plugins={servicePlugins(plugins, comfy).map((p) => p.id)} waiting={waiting} badge={comfyBadge}>
        <ValueField id="comfyui-url" label="Server URL" value={saved?.comfyuiUrl} draft={url} onDraft={setUrl}
          placeholder="http://127.0.0.1:8188 (default)" />
        <SecretField {...secretProps(COMFYUI_TOKEN, "Token")} />
        <ValueField id="comfyui-packs" label="Workflow-pack folder" value={saved?.comfyuiPacksDir} draft={packs} onDraft={setPacks}
          placeholder="(the bundled packs)" action={<button type="button" onClick={() => void chooseFolder()}>Choose folder…</button>} />
        {coreRestart.needed ? (
          <div className="settings-note" role="status" data-testid="comfyui-restart-note">
            The core reads workflow packs when it loads its plugins: this folder needs a core restart.{" "}
            <button type="button" data-testid="comfyui-restart" disabled={restarting} onClick={() => void restartCore()}>Restart core</button>
            {restartState ? <span className="muted"> {restartState}</span> : null}
          </div>
        ) : null}
      </ServiceCard>

      <div className="settings-actions">
        {saveError ? <span className="error" role="alert" data-testid="connections-error">{saveError}</span> : null}
        {savedNote ? <span className="muted" role="status" data-testid="connections-saved">{savedNote}</span> : null}
        <button type="button" className="primary" data-testid="connections-save" disabled={!dirty || saving || removing} onClick={() => void save()}>
          {saving ? "Saving…" : "Save"}
        </button>
      </div>
    </section>
  );
}

function secretBadge(state: SecretState, input: SecretInput): [BadgeKind, string] {
  if (input.error) return ["error", "Error"];
  if (state.kind === "env") return ["env", "Environment variable"];
  if (state.kind === "stored") return ["ok", "Set"];
  if (state.kind === "unavailable") return ["error", "Unavailable"];
  return ["none", "Not set"];
}

function ServiceCard({ service, plugins, waiting, badge, children }: {
  service: Service;
  plugins: string[];
  /** Why the service's plugins are not known yet. */
  waiting: string | null;
  badge: [BadgeKind, string];
  children: ReactNode;
}) {
  return (
    <fieldset className="settings-card" data-testid={`service-${service.id}`}>
      <legend>
        {service.label} <StatusBadge kind={badge[0]} testId={`service-${service.id}-state`}>{badge[1]}</StatusBadge>
      </legend>
      {children}
      <HealthCheck pluginIds={plugins} waiting={waiting} testId={`service-${service.id}`} />
    </fieldset>
  );
}

function SecretField({ name, label, state, input, available, busy, inputRef, onInput, onReplace, onCancel, onRemove }: {
  name: SecretName;
  label: string;
  state: SecretState;
  input: SecretInput;
  available: boolean;
  /** A change is on its way: no other may be started. */
  busy: boolean;
  inputRef: RefObject<HTMLInputElement | null>;
  onInput: (filled: boolean) => void;
  onReplace: () => void;
  onCancel: () => void;
  onRemove: () => void;
}) {
  const id = `secret-${name}`;
  let control: ReactNode;
  let note: string | null = null;
  if (state.kind === "env") {
    control = <input id={id} className="settings-input" disabled value={`Using the environment variable ${state.env}`} readOnly />;
    note = "The environment variable wins, so this field is locked. Remove the variable to set the value here.";
  } else if (state.kind === "stored" && !input.editing) {
    control = (
      <>
        <span id={id} className="settings-input masked" data-testid={`${id}-masked`} aria-label={`${label} is set`}>●●●●●●●● set</span>
        <button type="button" data-testid={`${id}-replace`} disabled={busy} onClick={onReplace}>Replace</button>
        <button type="button" data-testid={`${id}-remove`} disabled={busy} onClick={onRemove}>Remove</button>
      </>
    );
    note = "The value is never shown again. To change it, paste a new one.";
  } else {
    control = (
      <>
        <input
          id={id}
          ref={inputRef}
          className="settings-input"
          type="password"
          autoComplete="off"
          spellCheck={false}
          placeholder={available ? "Paste the value…" : "Not available on this computer"}
          disabled={!available}
          data-testid={`${id}-input`}
          onInput={(e) => onInput(e.currentTarget.value.trim().length > 0)}
        />
        {state.kind === "stored" ? <button type="button" onClick={onCancel}>Cancel</button> : null}
      </>
    );
  }
  return (
    <div className="settings-field" data-testid={id} data-state={state.kind}>
      <label htmlFor={id}>{label}</label>
      <div className="settings-control">{control}</div>
      {note ? <p className="settings-help">{note}</p> : null}
      {input.error ? <p className="error settings-help" role="alert" data-testid={`${id}-error`}>{input.error}</p> : null}
    </div>
  );
}

function ValueField({ id, label, value, draft, onDraft, placeholder, action }: {
  id: string;
  label: string;
  value: ConnectionValue | undefined;
  draft: string | null;
  onDraft: (value: string) => void;
  placeholder: string;
  action?: ReactNode;
}) {
  const locked = value?.source === "env";
  return (
    <div className="settings-field" data-testid={id} data-state={value?.source ?? "none"}>
      <label htmlFor={id}>{label}</label>
      <div className="settings-control">
        <input id={id} className="settings-input" value={draft ?? fieldText(value)} placeholder={placeholder} disabled={locked}
          spellCheck={false} onChange={(e) => onDraft(e.target.value)} />
        {locked ? null : action}
      </div>
      {locked ? <p className="settings-help">The environment variable {value.env} wins, so this field is locked.</p> : null}
    </div>
  );
}
