/**
 * Settings → Agents: the ACP agents the `prompt.acp-*` plugins run. The built-in agents need no
 * setting (they sign in on their own); the row says whether their command was found and checks the
 * plugin. The custom agent takes a command, which runs a program on this computer: the field warns and
 * asks for a confirmation before saving. The command is an app value (`PUT /connections`), never part
 * of a project or a run record.
 *
 * Rows come from the list of agent entries (`AGENTS`) the assistant dock selects from.
 */
import { useState } from "react";
import { useConnections, useConnectionsUpdate, usePlugins } from "../core/queries.ts";
import { missingPluginText, type Plugin } from "../plugins/model.ts";
import { AGENTS, type AgentEntry, agentState, connectionChanges, fieldText } from "./model.ts";
import { HealthCheck, StatusBadge } from "./parts.tsx";

/** The Agents section of the Settings dialog: the built-in agents, whether each is ready, and the command of a custom one. */
export function AgentsSection() {
  const plugins = usePlugins();
  const byId = new Map((plugins.data?.plugins ?? []).map((p) => [p.id, p]));
  return (
    <section aria-labelledby="settings-agents-title" className="settings-section" data-testid="settings-agents">
      <h3 id="settings-agents-title">Agents</h3>
      <p className="muted">
        Your AI agents (ACP): the assistant dock chooses among them, and the plugins that hand prompts and steps to an agent use
        them. Each agent signs in on its own. The assistant's agent can read the open project, with its images and saved
        prompts, and the agent's provider may receive what it reads.
      </p>
      <h4>Built in</h4>
      <ul className="settings-agents">
        {AGENTS.filter((a) => a.kind === "builtin").map((agent) => (
          <AgentRow key={agent.pluginId} agent={agent} plugin={byId.get(agent.pluginId)} plugins={plugins} />
        ))}
      </ul>
      {AGENTS.filter((a) => a.kind === "custom").map((agent) => (
        <CustomAgent key={agent.pluginId} agent={agent} plugin={byId.get(agent.pluginId)} plugins={plugins} />
      ))}
    </section>
  );
}

/** `plugins`: the read of the list, for an agent whose plugin is not in it. */
interface AgentProps {
  agent: AgentEntry;
  plugin: Plugin | undefined;
  plugins: { data: unknown; error: unknown };
}

function AgentRow({ agent, plugin, plugins }: AgentProps) {
  const state = agentState(plugin);
  const testId = `agent-${agent.pluginId}`;
  return (
    <li className="settings-agent" data-testid={testId}>
      <b>{agent.label}</b>
      <StatusBadge kind={state.ok ? "ok" : "none"} testId={`${testId}-state`}>{state.ok ? "Command found" : plugin ? "Not available" : missingPluginText(plugins, "Not installed")}</StatusBadge>
      {state.ok || !plugins.data ? null : <span className="settings-help">{state.text}</span>}
      {plugin ? <HealthCheck pluginIds={[agent.pluginId]} label="Check" testId={testId} /> : null}
    </li>
  );
}

function CustomAgent({ agent, plugin, plugins }: AgentProps) {
  const connections = useConnections();
  const update = useConnectionsUpdate();
  const saved = connections.data?.acpAgentCommand;
  const [draft, setDraft] = useState<string | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const locked = saved?.source === "env";
  const changes = connectionChanges(connections.data, draft === null ? {} : { acpAgentCommand: draft });
  const next = changes.acpAgentCommand;
  const dirty = next !== undefined;
  // Clearing the command runs nothing, so only a new command needs the confirmation.
  const needsConfirm = dirty && next !== null;
  const state = agentState(plugin);
  const testId = "agent-custom";

  const save = () => {
    setNote(null);
    update.mutate(changes, {
      onSuccess: () => {
        setDraft(null);
        setConfirmed(false);
        setNote("Saved. The next job uses this command.");
      },
    });
  };

  return (
    <fieldset className="settings-card" data-testid={testId}>
      <legend>
        Custom ({agent.pluginId}){" "}
        <StatusBadge kind={locked ? "env" : state.ok ? "ok" : "none"} testId={`${testId}-state`}>
          {locked ? "Environment variable" : state.ok ? "Command found" : missingPluginText(plugins, "Not set")}
        </StatusBadge>
      </legend>
      <div className="settings-field">
        <label htmlFor="agent-custom-command">Command</label>
        <div className="settings-control">
          <input id="agent-custom-command" className="settings-input mono" value={draft ?? fieldText(saved)} disabled={locked}
            spellCheck={false} placeholder='["C:/tools/my-agent.exe", "acp"]' data-testid="agent-custom-command"
            onChange={(e) => { setDraft(e.target.value); setConfirmed(false); setNote(null); }} />
        </div>
        <p className="settings-help">
          {locked
            ? `The environment variable ${saved.env} wins, so this field is locked.`
            : "A JSON array or one command line. Left empty, this plugin shows as not available."}
        </p>
        {!state.ok && plugin && !dirty ? <p className="settings-help">{state.text}</p> : null}
      </div>
      <p className="settings-callout" data-testid="agent-custom-warning">
        ⚠ This command runs as a program on this computer. Only enter a command you trust. It is not saved in project files or run records.
      </p>
      <label className="settings-confirm">
        <input type="checkbox" checked={confirmed} disabled={locked || !needsConfirm} data-testid="agent-custom-confirm"
          onChange={(e) => setConfirmed(e.target.checked)} />
        I understand, and this command may run on this computer
      </label>
      <div className="settings-actions">
        {update.error ? <span className="error" role="alert" data-testid="agent-custom-error">{update.error.message}</span> : null}
        {note ? <span className="muted" role="status">{note}</span> : null}
        {plugin ? <HealthCheck pluginIds={[agent.pluginId]} label="Check" testId={testId} /> : null}
        <button type="button" className="primary" data-testid="agent-custom-save"
          disabled={locked || !dirty || (needsConfirm && !confirmed) || update.isPending} onClick={save}>
          {update.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </fieldset>
  );
}
