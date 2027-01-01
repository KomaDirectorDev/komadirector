/**
 * The assistant dock: chat with an ACP agent that operates the app through the core.
 * It has its own place on the right, beside the Jobs and Plugins drawers, and keeps its width and open
 * state in app settings. Which agents exist is the Settings dialog's list (Settings › Agents); the dock
 * only selects one. The core starts the agent and owns the session, so the dock only shows the core's
 * transcript and sends the user's messages and decisions.
 */
import {
  type KeyboardEvent,
  type PointerEvent,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  useAssistant,
  useAssistantActions,
  useAssistantThread,
  useAssistantThreads,
  useConnections,
  usePlugins,
  useProject,
  useShownAssistantScope,
  useShownOpening,
  useSetting,
} from "../core/queries.ts";
import type { Schema } from "@komadirector/core-client";
import { markDropZone } from "../frame/dropZone.ts";
import { missingPluginText } from "../plugins/model.ts";
import { type AssistantAgent, assistantAgents, selectedAgent } from "../settings/model.ts";
import { useUi } from "../state/ui.ts";
import {
  AGENT_KEY,
  DOCK_DEFAULT_WIDTH,
  DOCK_MAX_WIDTH,
  DOCK_MIN_WIDTH,
  MODES,
  MODE_KEY,
  type PendingStop,
  type PermissionMode,
  RUN_PLAN_TEXT,
  SESSION_MODES,
  agentForgets,
  canStartThread,
  threadToContinue,
  threadToRead,
  clampDockWidth,
  isMode,
  isRunning,
  pendingApprovals,
  planReady,
  stillStopping,
  threadDate,
  threadTitle,
  usageLabel,
} from "./model.ts";
import { composerSnapshot, failureText, newClientMessageId, useAssistantDraftStore } from "./draft.ts";
import { Editor, type Message } from "./Editor.tsx";
import { ThreadView } from "./ThreadView.tsx";

const isAgentId = (v: unknown): v is string | null => v === null || typeof v === "string";
const MANAGE_AGENTS = "__manage";
/** Pixels an arrow key moves the dock's edge. */
const RESIZE_STEP = 16;

/** The assistant dock: the thread view, its controls and history; resets the shown past thread when the opening changes and shows "Stopping…" until a stopped thread's status arrives. */
export function AssistantDock({ width, onResize, onClose }: {
  width: number;
  onResize: (width: number) => void;
  onClose: () => void;
}) {
  const assistant = useAssistant();
  const actions = useAssistantActions();
  const requestSettings = useUi((s) => s.requestSettings);
  const plugins = usePlugins();
  const connections = useConnections();
  const agents = assistantAgents(plugins.data?.plugins ?? [], connections.data);
  const [savedAgent, setSavedAgent] = useSetting<string | null>(AGENT_KEY, null, isAgentId);
  const agent = selectedAgent(agents, savedAgent);
  const [savedMode, setSavedMode, modeState] = useSetting<PermissionMode>(MODE_KEY, "manual", isMode, {
    sessionScoped: true,
    // Auto and Accept edits name the core's mode revision, so they wait for earlier choices to be answered;
    // Manual and Plan always win and go out at once.
    waitsForEarlier: (m) => SESSION_MODES.includes(m),
  });
  const project = useProject();
  const projectSession = project.data?.session ?? null;
  // Every control names the opening rendered when the user acts.
  const shownOpening = useShownOpening();
  const status = assistant.data;
  const running = isRunning(status);
  // The Stop the user sent, for its opening and thread instance: "Stopping…" until the status says that
  // thread stopped or was replaced, whenever that status arrives.
  const [pendingStop, setPendingStop] = useState<PendingStop | null>(null);
  // Derived, never reset by an effect: thread instances only grow and openings are never reused, so a past
  // Stop never applies to a new thread.
  const stopping = stillStopping(pendingStop, status, projectSession);
  // Reconcile a lost event even without a reconnect. The query also refreshes on hello.
  const refresh = assistant.refetch;
  useEffect(() => {
    if (!stopping) return;
    const timer = setInterval(() => void refresh({ cancelRefetch: false }), 2000);
    return () => clearInterval(timer);
  }, [stopping, refresh, pendingStop]);
  // While an agent runs, the core's mode is the one in force (the core applies every choice to it);
  // a choice on its way shows at once.
  const mode = running && status && !modeState.pending ? status.mode : savedMode;
  const entries = status?.entries ?? [];
  // The message box's own start and send answer elsewhere, also while the dock is closed.
  const sendFailure = useAssistantDraftStore((s) => s.failure);
  const error = [actions.start, actions.prompt, actions.cancel, actions.stop, actions.decide, actions.option, actions.deleteThread].find((m) => m.error)?.error ?? modeState.error;
  // One write: the core stores the choice for the next thread and applies it at once to an agent that is
  // running or starting. It carries the project session the user chose in, captured here, whatever is
  // on screen when it goes out, so the core never takes a choice made in A as B's. Resolves to whether the
  // core took it.
  const chooseMode = async (next: PermissionMode): Promise<boolean> => {
    const origin = projectSession;
    console.info(`assistant: mode ${next} chosen ${origin ? "in the open project" : "with no project open"}`);
    const taken = await setSavedMode(next, origin);
    if (!taken) console.warn(`assistant: mode ${next} was not taken by the core`);
    return taken;
  };
  // "Add an agent" only once both lists are known, so it never flashes while they load.
  const known = plugins.data !== undefined && connections.data !== undefined;
  const noAgent = known && agent === null && !running && entries.length === 0;

  const [live, setLive] = useState<number | null>(null);
  const shown = live ?? width;
  // A past thread shown to read (null: the current thread). It belongs to the opening it was picked in:
  // another opening (New, Open, Close, a reopen) shows its own current thread.
  const [viewing, setViewing] = useState<string | null>(null);
  const opening = project.data?.opening ?? null;
  const [viewingIn, setViewingIn] = useState(opening);
  if (viewingIn !== opening) {
    setViewingIn(opening);
    if (viewing !== null) {
      console.info("assistant: another project opening; closing the past thread on screen");
      setViewing(null);
    }
  }
  // The bar of the ended current thread goes away for good once an agent runs in it again, whoever started it.
  if (threadToRead(viewing, status) !== viewing) setViewing(null);
  // The current thread is on screen already: it is read from the status, not from its file.
  const readingCurrent = viewing !== null && viewing === status?.threadId;
  const past = useAssistantThread(readingCurrent ? null : viewing);
  const usage = running ? usageLabel(status?.usage) : null;

  const requestStop = async (): Promise<void> => {
    if (!status || !running || stopping) return;
    const pending: PendingStop = { opening: projectSession, instance: status.threadInstance };
    console.info("assistant: stop sent for the current thread");
    setPendingStop(pending);
    try {
      await actions.stop.mutateAsync({ threadInstance: pending.instance, opening: shownOpening });
    } catch {
      console.warn("assistant: stop was not taken by the core");
      setPendingStop((current) => current === pending ? null : current);
    }
  };
  const canStart = canStartThread(status, actions.start.isPending);
  const startThread = (resume?: string) => {
    if (!canStart) return;
    if (!agent) {
      requestSettings("agents");
      return;
    }
    setViewing(null);
    useAssistantDraftStore.getState().setFailure(null);
    actions.start.mutate({ command: agent.command, mode: savedMode, ...(resume ? { resume } : {}), opening: shownOpening });
  };
  const title = viewing && !readingCurrent ? (past.data?.title ?? "") : threadTitle(entries);

  return (
    <aside
      className="dock assistant"
      aria-label="Assistant"
      data-testid="assistant-dock"
      style={{ width: shown }}
      onDropCapture={() => markDropZone("assistant")}
    >
      <Resizer width={shown} onLive={setLive} onCommit={(w) => { setLive(null); onResize(w); }} />
      <header className="drawer-head assistant-head">
        <h2 className="assistant-title" data-testid="assistant-title" title={title}>
          {title}
        </h2>
        <span className="spacer" />
        <History
          current={status?.threadId ?? null}
          onPick={(id) => setViewing(threadToRead(id, status))}
        />
        <button
          type="button"
          data-testid="assistant-new-thread"
          aria-label="New thread"
          title={agent ? `New thread with ${agent.label}` : "Add an agent first"}
          disabled={!canStart}
          onClick={() => startThread()}
        >
          +
        </button>
        <DockMenu
          running={running && !stopping}
          onSettings={() => requestSettings("agents")}
          onStop={() => void requestStop()}
          onClose={onClose}
        />
      </header>
      {status?.state === "error" ? (
        <p className="banner bad" data-testid="assistant-error">
          {status.message}
        </p>
      ) : null}
      {stopping ? (
        <p className="banner" data-testid="assistant-stopping">
          Stopping…
        </p>
      ) : null}
      {error ? <p className="error pad">{error.message}</p> : null}
      {sendFailure ? (
        <p className="error pad" data-testid="assistant-send-error">
          {sendFailure}
        </p>
      ) : null}
      {!status ? (
        <p className="muted pad">Loading…</p>
      ) : viewing ? (
        <PastThread
          label={readingCurrent ? "Current thread · no agent running" : past.data ? `Past thread · ${threadDate(past.data.updated)}` : "Past thread"}
          entries={readingCurrent ? entries : past.data?.entries}
          error={readingCurrent ? undefined : past.error?.message}
          canContinue={agent !== null && canStart}
          continueLabel={agent ? `Continue with ${agent.label}` : "Add an agent first"}
          deleting={actions.deleteThread.isPending}
          onContinue={() => startThread(viewing)}
          // The core keeps showing the current thread after its file is deleted, so it is not offered there.
          onDelete={readingCurrent ? null : () => actions.deleteThread.mutate({ id: viewing, opening: shownOpening }, { onSuccess: () => setViewing(null) })}
          onBack={() => setViewing(null)}
        />
      ) : noAgent ? (
        <EmptyState onAdd={() => requestSettings("agents")} />
      ) : (
        <Thread
          // One composer per opening: its draft, attachments and a message waiting for the agent stay with
          // the project they were written in, and a late send of A never clears what was typed in B.
          key={shownOpening}
          opening={shownOpening}
          agent={agent}
          stopping={stopping}
          mode={savedMode}
          modePending={modeState.pending}
          noProject={projectSession === null}
          onMode={chooseMode}
        />
      )}
      <footer className="assistant-foot">
        <select
          aria-label="Agent"
          data-testid="assistant-agent-select"
          value={agent?.id ?? ""}
          onChange={(e) => {
            if (e.target.value === MANAGE_AGENTS) requestSettings("agents");
            else setSavedAgent(e.target.value);
          }}
        >
          {agent ? null : <option value="">{missingPluginText(plugins, "No agent")}</option>}
          {agents.map((a) => (
            <option key={a.id} value={a.id} disabled={!a.ready}>
              {a.ready ? a.label : `${a.label} — ${missingPluginText(plugins, a.reason)}`}
            </option>
          ))}
          <option value={MANAGE_AGENTS}>Manage agents…</option>
        </select>
        <select
          aria-label="Permission mode"
          data-testid="assistant-mode"
          value={mode}
          title={MODES.find((m) => m.id === mode)?.description}
          onChange={(e) => {
            if (isMode(e.target.value)) void chooseMode(e.target.value).catch(() => undefined);
          }}
        >
          {MODES.map((m) => (
            <option
              key={m.id}
              value={m.id}
              title={projectSession === null && SESSION_MODES.includes(m.id) ? "Open a project first" : m.description}
              disabled={projectSession === null && SESSION_MODES.includes(m.id)}
            >
              {m.label}
            </option>
          ))}
        </select>
        {running
          ? (status?.agentOptions ?? []).map((o) => (
              <select
                key={o.id}
                aria-label={o.name}
                title={o.name}
                data-testid="assistant-option"
                data-category={o.category}
                value={o.currentValue}
                disabled={stopping || actions.option.isPending}
                onChange={(e) => actions.option.mutate({ id: o.id, value: e.target.value, opening: shownOpening })}
              >
                {o.choices.map((c) => (
                  <option key={c.value} value={c.value}>
                    {c.name}
                  </option>
                ))}
              </select>
            ))
          : null}
        <span className="spacer" />
        {usage ? (
          <span className="muted" data-testid="assistant-usage" title={`Context: ${status?.usage?.used ?? 0} of ${status?.usage?.size ?? 0} tokens`}>
            {usage}
          </span>
        ) : null}
        {status?.agent ? (
          <span className="muted assistant-agent" data-testid="assistant-agent" title={`${status.agent.title ?? status.agent.name} ${status.agent.version}`}>
            {status.agent.title ?? status.agent.name} {status.agent.version}
          </span>
        ) : null}
      </footer>
    </aside>
  );
}

/** The dock's left edge: drag (or arrow keys) to resize, double-click for the default width. */
function Resizer({ width, onLive, onCommit }: { width: number; onLive: (w: number) => void; onCommit: (w: number) => void }) {
  const drag = useRef<{ x: number; width: number; last: number } | null>(null);
  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { x: e.clientX, width, last: width };
  };
  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d) return;
    // The dock sits on the right: moving the edge left makes it wider.
    d.last = clampDockWidth(d.width + d.x - e.clientX, window.innerWidth);
    onLive(d.last);
  };
  const end = () => {
    const d = drag.current;
    drag.current = null;
    if (d) onCommit(d.last);
  };
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const step = e.key === "ArrowLeft" ? RESIZE_STEP : e.key === "ArrowRight" ? -RESIZE_STEP : 0;
    if (step === 0) return;
    e.preventDefault();
    onCommit(clampDockWidth(width + step, window.innerWidth));
  };
  return (
    <div
      className="dock-resizer"
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize the assistant"
      aria-valuemin={DOCK_MIN_WIDTH}
      aria-valuemax={DOCK_MAX_WIDTH}
      aria-valuenow={width}
      tabIndex={0}
      data-testid="assistant-dock-resize"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={end}
      onPointerCancel={end}
      onKeyDown={onKeyDown}
      onDoubleClick={() => onCommit(clampDockWidth(DOCK_DEFAULT_WIDTH, window.innerWidth))}
    />
  );
}

/** The header's ⋯ menu: agent settings, stop the agent, close the dock. */
/** A header popover: open state, closed by a click elsewhere or Escape. */
function usePopover() {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: globalThis.PointerEvent) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    const escape = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);
  return [open, setOpen, root] as const;
}

/** The project's past threads (app data, `GET /assistant/threads`), most recent first. */
function History({ current, onPick }: { current: string | null; onPick: (id: string) => void }) {
  const [open, setOpen, root] = usePopover();
  const threads = useAssistantThreads(open);
  const list = threads.data?.threads ?? [];
  return (
    <div className="dock-menu" ref={root}>
      <button
        type="button"
        aria-label="Thread history"
        title="Past threads of this project"
        aria-haspopup="menu"
        aria-expanded={open}
        data-testid="assistant-history"
        onClick={() => setOpen((o) => !o)}
      >
        ◷
      </button>
      {open ? (
        <div className="menu-list assistant-history-list" role="menu" data-testid="assistant-history-list">
          {threads.isPending ? <p className="muted pad">Loading…</p> : null}
          {threads.data && list.length === 0 ? <p className="muted pad">No past threads in this project yet.</p> : null}
          {list.map((t) => (
            <button
              key={t.id}
              type="button"
              role="menuitem"
              data-testid="assistant-history-item"
              data-thread-id={t.id}
              aria-current={t.id === current ? "true" : undefined}
              title={t.agent ? `${t.title} — ${t.agent}` : t.title}
              onClick={() => {
                setOpen(false);
                onPick(t.id);
              }}
            >
              <span className="assistant-history-title">{t.title}</span>
              <span className="muted">
                {t.id === current ? "current · " : ""}
                {threadDate(t.updated)}
              </span>
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** A past thread, or the current one after its agent ended, to read; Continue reopens it with the selected agent. */
function PastThread({ label, entries, error, canContinue, continueLabel, deleting, onContinue, onDelete, onBack }: {
  label: string;
  /** Undefined while the thread is being read. */
  entries: Schema<"AssistantEntry">[] | undefined;
  error: string | undefined;
  canContinue: boolean;
  continueLabel: string;
  deleting: boolean;
  onContinue: () => void;
  /** Null: this thread cannot be deleted here. */
  onDelete: (() => void) | null;
  onBack: () => void;
}) {
  return (
    <>
      <div className="assistant-bar" data-testid="assistant-past">
        <span className="muted">{label}</span>
        <span className="spacer" />
        <button type="button" className="primary" data-testid="assistant-history-continue" disabled={!canContinue || !entries} title={continueLabel} onClick={onContinue}>
          Continue
        </button>
        {onDelete ? (
          <button type="button" data-testid="assistant-history-delete" disabled={deleting || !entries} onClick={onDelete}>
            Delete
          </button>
        ) : null}
        <button type="button" data-testid="assistant-history-back" onClick={onBack}>
          Back
        </button>
      </div>
      {error ? <p className="error pad">{error}</p> : null}
      <ThreadView entries={entries ?? []} empty={entries ? "This thread is empty." : "Loading…"} />
    </>
  );
}

function DockMenu({ running, onSettings, onStop, onClose }: {
  running: boolean;
  onSettings: () => void;
  onStop: () => void;
  onClose: () => void;
}) {
  const [open, setOpen, root] = usePopover();
  const pick = (action: () => void) => () => {
    setOpen(false);
    action();
  };
  return (
    <div className="dock-menu" ref={root}>
      <button type="button" aria-label="More" aria-haspopup="menu" aria-expanded={open} data-testid="assistant-menu" onClick={() => setOpen((o) => !o)}>
        ⋯
      </button>
      {open ? (
        <div className="menu-list" role="menu">
          <button type="button" role="menuitem" data-testid="assistant-agent-settings" onClick={pick(onSettings)}>
            Agent settings…
          </button>
          {running ? (
            <button type="button" role="menuitem" data-testid="assistant-stop" onClick={pick(onStop)}>
              Stop agent
            </button>
          ) : null}
          <button type="button" role="menuitem" data-testid="assistant-close" onClick={pick(onClose)}>
            Close
          </button>
        </div>
      ) : null}
    </div>
  );
}

function EmptyState({ onAdd }: { onAdd: () => void }) {
  return (
    <div className="assistant-empty pad" data-testid="assistant-empty">
      <h3>Add an agent</h3>
      <p className="muted">
        The assistant is an AI agent you choose (any agent that speaks the Agent Client Protocol). It runs on this computer with
        your own login or API key, and works in the app with its tools. Set one up in Settings › Agents.
      </p>
      <button type="button" className="primary" data-testid="assistant-add-agent" onClick={onAdd}>
        Add an agent
      </button>
    </div>
  );
}

/**
 * The transcript and the message editor of one opening. Sending while no agent runs starts the selected agent
 * first, in the conversation on screen when there is one, and sends the message once that thread is
 * ready: the message is bound to `opening` and to the thread instance the start answered with, and is dropped
 * if either changed.
 */
function Thread({ opening, agent, stopping, mode, modePending, noProject, onMode }: {
  /** The opening this view was rendered for; the parent mounts a new view for another one. */
  opening: string;
  agent: AssistantAgent | null;
  stopping: boolean;
  /** The mode a thread this view starts begins with. */
  mode: PermissionMode;
  /** A mode choice is on its way to the core. */
  modePending: boolean;
  /** No project is open: Auto and Accept edits cannot be chosen. */
  noProject: boolean;
  /** Chooses a mode; resolves to whether the core took it. */
  onMode: (mode: PermissionMode) => Promise<boolean>;
}) {
  const status = useAssistant().data;
  const actions = useAssistantActions();
  const projectSession = useProject().data?.session ?? null;
  const shownScope = useShownAssistantScope();
  const waitingFirst = useAssistantDraftStore((s) => s.waiting);
  const sending = useAssistantDraftStore((s) => s.sending);
  const entries = status?.entries ?? [];
  const state = status?.state;
  const busy = state === "busy";
  const ready = state === "ready";
  const canStart = canStartThread(status, actions.start.isPending);
  const waiting = pendingApprovals(entries).length > 0;

  // Sending while no agent runs stores the waiting message in the per-opening draft store and starts the agent;
  // `useAssistantDraft` in Workbench flushes it once that thread is ready, even if the dock closes.
  // Whatever fails, the store brings the message back into the box and keeps the reason for the dock.
  const send = (message: Message): Promise<boolean> => {
    const draft = useAssistantDraftStore.getState();
    if (stopping || draft.waiting !== null || draft.sending !== null) return Promise.resolve(false);
    const sent = composerSnapshot(draft.text, draft.chips);
    const clientId = newClientMessageId();
    if (ready) {
      const target = { clientId, sent };
      draft.startSending(target);
      return actions.prompt.mutateAsync({ ...message, clientId, opening }).then(
        () => useAssistantDraftStore.getState().finishSending(target, null),
        (error: unknown) => {
          console.warn("assistant: sending a message failed");
          return useAssistantDraftStore.getState().finishSending(target, failureText("send", error));
        },
      );
    }
    if (!canStart || !agent) return Promise.resolve(false);
    const entry = { clientId, opening, message, instance: null as number | null, sent };
    draft.setWaiting(entry);
    // The conversation on screen goes on, also after its agent ended or was stopped; only New begins another.
    const resume = threadToContinue(status);
    if (resume !== undefined) console.info("assistant: the message continues the conversation on screen");
    // Use `mutateAsync` rather than per-call `mutate` callbacks: TanStack Query skips per-call callbacks
    // when `Thread` unmounts (such as when the user closes the dock while the agent is still starting).
    void actions.start.mutateAsync({ command: agent.command, mode, ...(resume === undefined ? {} : { resume }), opening }).then(
      ({ status: started }) => {
        useAssistantDraftStore.getState().bindWaitingInstance(entry, started.threadInstance);
      },
      (error: unknown) => {
        console.warn("assistant: starting the agent for a message failed");
        useAssistantDraftStore.getState().returnWaiting(entry, failureText("start", error));
      },
    );
    return Promise.resolve(false);
  };

  return (
    <>
      <div className="assistant-bar">
        <span className={`pill ${busy ? "run" : ready ? "ok" : ""}`} data-testid="assistant-state" data-state={state}>
          {waiting ? "waiting for you" : (state ?? "")}
        </span>
      </div>
      <ThreadView
        entries={entries}
        empty={state === "starting" ? "Starting the agent…" : agent ? `Ask ${agent.label} to do something with your project.` : "Choose an agent below."}
      />
      {planReady(status?.mode, state, entries) ? (
        <div className="assistant-plan-run" data-testid="assistant-plan-run">
          <span className="muted">Approve the plan:</span>
          {(["manual", "auto"] as const).map((next) => (
            <button
              key={next}
              type="button"
              className={next === "manual" ? "primary" : undefined}
              data-testid="assistant-run-plan"
              data-mode={next}
              disabled={stopping || modePending || actions.prompt.isPending || (noProject && SESSION_MODES.includes(next))}
              title={noProject && SESSION_MODES.includes(next) ? "Open a project first" : MODES.find((m) => m.id === next)?.description}
              onClick={() => {
                // The plan was presented in this project session and thread: run it only there.
                const session = projectSession;
                const origin = opening;
                const threadId = status?.threadId ?? null;
                const threadInstance = status?.threadInstance ?? null;
                void onMode(next).then((taken) => {
                  if (!taken || threadId === null) return;
                  const shown = shownScope();
                  if (shown.session !== session || shown.threadId !== threadId || shown.threadInstance !== threadInstance) {
                    console.warn("assistant: the project or thread changed before the plan could run; not sent");
                    return;
                  }
                  const { epoch, setFailure } = useAssistantDraftStore.getState();
                  setFailure(null);
                  void actions.prompt
                    .mutateAsync({ text: RUN_PLAN_TEXT, images: [], mentions: [], threadId, threadInstance, opening: origin })
                    .catch((error: unknown) => {
                      console.warn("assistant: the plan's run was refused by the core");
                      // Not in another project's dock.
                      if (useAssistantDraftStore.getState().epoch === epoch) setFailure(failureText("send", error));
                    });
                });
              }}
            >
              Run as {next === "manual" ? "Manual" : "Auto"}
            </button>
          ))}
        </div>
      ) : null}
      {agent && agentForgets(status, agent.command) ? (
        <p className="muted pad" data-testid="assistant-forgets">
          {agent.label} does not remember this conversation. New thread (+) starts a separate one.
        </p>
      ) : null}
      <Editor
        busy={busy}
        sending={sending !== null || waitingFirst !== null}
        canSend={!stopping && waitingFirst === null && sending === null && (ready || (canStart && agent !== null))}
        imagePrompts={status?.imagePrompts ?? false}
        onSend={send}
        onStop={() => actions.cancel.mutate({ opening })}
      />
    </>
  );
}
