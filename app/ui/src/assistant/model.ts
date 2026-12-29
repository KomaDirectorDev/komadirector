/**
 * The assistant panel's data: the core's assistant status and transcript, patched by events,
 * the checks for what an agent asks the UI to show, and the dock's size and title. Pure functions,
 * unit-tested. Which agents exist is the Settings dialog's list (`settings/model.ts`, `assistantAgents`).
 */
import type { CoreEvent, Schema } from "@komadirector/core-client";
import type { CompareMode, Workspace } from "../state/ui.ts";

export type AssistantStatus = Schema<"AssistantStatus">;
export type AssistantEntry = Schema<"AssistantEntry">;
type Changed = Extract<CoreEvent, { type: "assistant.changed" }>["assistant"];
type UiCommandEvent = Extract<CoreEvent, { type: "ui.command" }>;

/** The core keeps at most this many entries; the panel does the same. */
export const MAX_ENTRIES = 500;

/** Puts an entry in place (same id) or at the end. */
export function upsertEntry(status: AssistantStatus, entry: AssistantEntry): AssistantStatus {
  const i = status.entries.findIndex((e) => e.id === entry.id);
  const entries = i >= 0 ? status.entries.map((e, j) => (j === i ? entry : e)) : [...status.entries, entry].slice(-MAX_ENTRIES);
  return { ...status, entries };
}

/**
 * A new status; starting a session or clearing the active thread (project switch) clears the transcript.
 * A change older than the status shown (a lower `revision`) is ignored.
 */
export function applyChanged(status: AssistantStatus | undefined, changed: Changed): AssistantStatus {
  if (isOlder(changed, status)) return status as AssistantStatus;
  const clearedThread = status !== undefined && status.threadId !== null && changed.threadId === null;
  const entries = changed.state === "starting" || clearedThread ? [] : (status?.entries ?? []);
  return { ...changed, entries };
}

/** The project opening a cached status was read for, when it is noted (`core/readFor.ts`). */
interface MaybeReadFor {
  readonly readFor?: string | null;
}

/**
 * The status to keep when a snapshot arrives: never one older (a lower `revision`) than the cached
 * one, so a late answer does not undo state the core has reported since. A cached status of another project
 * (`readFor`) is never kept.
 */
export function newerStatus<S extends AssistantStatus & MaybeReadFor>(cached: S | undefined, status: S): S {
  return cached !== undefined && cached.readFor === status.readFor && isOlder(status, cached) ? cached : status;
}

/**
 * A status read (`GET /assistant`) reconciled with the cache: the read is awaited first, and only then
 * is the cache looked at, so an event that arrived while the read was on its way is not overwritten.
 */
export async function readNewer<S extends AssistantStatus & MaybeReadFor>(read: () => Promise<S>, cached: () => S | undefined): Promise<S> {
  const fresh = await read();
  return newerStatus(cached(), fresh);
}

/**
 * Reads something that belongs to the open project, with the scope (opening or session) it was read in, and
 * reads again when that scope changed while the answer was on its way. Without the second read the
 * answer is filed under a project no longer on screen (at launch: under none yet), so the UI hides it, and
 * nothing reads again: a refetch asked meanwhile joins the first read, because TanStack Query replaces a
 * read on its way only once the query has data. Each further read needs another switch, so this ends.
 */
export async function readInScope<T, S>(scopeNow: () => S, read: () => Promise<T>, onReread: () => void = () => {}): Promise<{ value: T; scope: S }> {
  for (;;) {
    const scope = scopeNow();
    const value = await read();
    if (scopeNow() === scope) return { value, scope };
    onReread();
  }
}

/** Whether `next` is older than `shown`: the same core process (revisions restart with it) and a lower revision. */
export function isOlder(next: Changed, shown: Changed | undefined): boolean {
  return shown !== undefined && next.coreInstance === shown.coreInstance && next.revision < shown.revision;
}

export function isRunning(status: AssistantStatus | undefined): boolean {
  return status !== undefined && (status.state === "starting" || status.state === "ready" || status.state === "busy");
}

/** Image files an agent can be sent (the core decodes and scales them down). */
export const ATTACHABLE_EXTENSIONS = ["png", "jpg", "jpeg", "webp", "gif"] as const;

/** At most this many images go with one message (the core's limit). */
export const MAX_ATTACHMENTS = 4;

/** The file name of a path (either separator). */
export function fileName(path: string): string {
  return path.split(/[\\/]/).pop() ?? path;
}

export function pendingApprovals(entries: readonly AssistantEntry[]): AssistantEntry[] {
  return entries.filter((e) => e.kind === "approval" && e.status === "pending");
}

/**
 * Splits a command line into program and arguments: whitespace separates, double or single quotes
 * group (no escapes, so Windows paths with backslashes stay as typed).
 */
export function parseCommand(line: string): string[] {
  const out: string[] = [];
  let current = "";
  let quote: '"' | "'" | null = null;
  let started = false;
  for (const ch of line) {
    if (quote) {
      if (ch === quote) quote = null;
      else current += ch;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      started = true;
    } else if (/\s/.test(ch)) {
      if (started) out.push(current);
      current = "";
      started = false;
    } else {
      current += ch;
      started = true;
    }
  }
  if (started) out.push(current);
  return out;
}

export function formatCommand(parts: readonly string[]): string {
  return parts.map((p) => (p === "" || /[\s"']/.test(p) ? `"${p}"` : p)).join(" ");
}

export type UiAction =
  | { kind: "workspace"; workspace: Workspace }
  | { kind: "gap"; gap: [string, string] }
  | { kind: "compare"; mode: CompareMode };

const WORKSPACES: readonly Workspace[] = ["arrange", "fill", "timeline"];
const COMPARE_MODES: readonly CompareMode[] = ["side-by-side", "flip", "onion"];

/** What a `ui.command` event asks for, or null when its arguments do not fit (it is ignored). */
export function uiAction(event: Pick<UiCommandEvent, "command" | "args">): UiAction | null {
  const { command, args } = event;
  if (command === "show_workspace") {
    const w = args.workspace;
    return WORKSPACES.includes(w as Workspace) ? { kind: "workspace", workspace: w as Workspace } : null;
  }
  if (command === "select_gap") {
    const { after, before } = args;
    return typeof after === "string" && typeof before === "string" && after && before ? { kind: "gap", gap: [after, before] } : null;
  }
  if (command === "set_compare_mode") {
    const m = args.mode;
    return COMPARE_MODES.includes(m as CompareMode) ? { kind: "compare", mode: m as CompareMode } : null;
  }
  return null;
}

/** One line for the top bar: what the assistant is doing. */
export function stateLabel(status: AssistantStatus | undefined): string | null {
  if (!status) return null;
  if (pendingApprovals(status.entries).length > 0) return "needs you";
  if (status.state === "busy") return "working";
  if (status.state === "starting") return "starting";
  if (status.state === "error") return "error";
  return null;
}

// ------------------------------------------------------------------ the dock

/** App settings that keep the dock's state across restarts (user settings, never in a project). */
export const DOCK_OPEN_KEY = "ui.assistant.open";
export const DOCK_WIDTH_KEY = "ui.assistant.width";
export const AGENT_KEY = "assistant.agent";
export const MODE_KEY = "assistant.mode";

/**
 * Permission modes. The dock only selects one; the core enforces it for every change the agent
 * asks for. No mode skips approvals altogether, and none covers a job that may reach outside the
 * computer or use a key: those are asked one call at a time.
 */
export type PermissionMode = "manual" | "accept_edits" | "plan" | "auto";

export const MODES: readonly { id: PermissionMode; label: string; description: string }[] = [
  { id: "manual", label: "Manual", description: "Ask for every project change (default)" },
  {
    id: "accept_edits",
    label: "Accept edits",
    description: "Allow reversible edits (order, prompts, choices, keys); ask before importing, generating or drafting",
  },
  { id: "plan", label: "Plan", description: "Read only: the agent shows a plan; approve it, then it runs as Manual or Auto" },
  { id: "auto", label: "Auto", description: "Allow all app tools for this project; never outside access or keys" },
];

export const isMode = (v: unknown): v is PermissionMode => MODES.some((m) => m.id === v);

/**
 * Modes that let changes through without asking. The core takes them only in the project session they
 * are chosen in, so the dock offers them only while a project is open.
 */
export const SESSION_MODES: readonly PermissionMode[] = ["accept_edits", "auto"];

/** The message that starts a plan the user approved (Plan mode, then Manual or Auto). */
export const RUN_PLAN_TEXT = "Go ahead with the plan.";

/**
 * Whether the dock offers to run a plan: Plan mode, the agent idle, and it has answered the user's last
 * message.
 */
export function planReady(mode: PermissionMode | undefined, state: string | undefined, entries: readonly Pick<AssistantEntry, "kind">[]): boolean {
  if (mode !== "plan" || state !== "ready") return false;
  const lastUser = entries.findLastIndex((e) => e.kind === "user");
  return lastUser >= 0 && entries.slice(lastUser + 1).some((e) => e.kind === "agent");
}

export const DOCK_DEFAULT_WIDTH = 420;
export const DOCK_MIN_WIDTH = 300;
export const DOCK_MAX_WIDTH = 900;
/** The workspace keeps at least this much of the window beside the dock. */
export const WORKSPACE_MIN_WIDTH = 360;

/** A width the dock can take in a window `windowWidth` wide: whole pixels, inside the bounds. */
export function clampDockWidth(width: number, windowWidth: number): number {
  const max = Math.max(DOCK_MIN_WIDTH, Math.min(DOCK_MAX_WIDTH, windowWidth - WORKSPACE_MIN_WIDTH));
  if (!Number.isFinite(width)) return Math.min(DOCK_DEFAULT_WIDTH, max);
  return Math.round(Math.min(max, Math.max(DOCK_MIN_WIDTH, width)));
}

export const isDockWidth = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v) && v > 0;

/** Longest thread title, in characters (the header shows one line). */
export const TITLE_MAX = 60;

/** The thread's title: its first message on one line, shortened; "New thread" before the first message. */
export function threadTitle(entries: readonly AssistantEntry[]): string {
  const first = entries.find((e) => e.kind === "user" && e.text.trim() !== "");
  if (!first) return "New thread";
  const line = first.text.trim().replace(/\s+/g, " ");
  return line.length > TITLE_MAX ? `${line.slice(0, TITLE_MAX - 1).trimEnd()}…` : line;
}

/** Whether a key event is the dock's toggle: Mod+Shift+A (Cmd on macOS, Ctrl elsewhere). */
export function isDockShortcut(e: Pick<KeyboardEvent, "key" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">): boolean {
  return (e.ctrlKey || e.metaKey) && e.shiftKey && !e.altKey && e.key.toLowerCase() === "a";
}

// ------------------------------------------------------------------ the thread view

export type PlanStatus = "pending" | "in_progress" | "completed";
export interface PlanItem {
  status: PlanStatus;
  content: string;
}

/** The agent's plan from its entry text (one `[status] content` line per item, as the core writes it). */
export function planItems(text: string): PlanItem[] {
  const items: PlanItem[] = [];
  for (const line of text.split("\n")) {
    const m = /^\[(pending|in_progress|completed)\]\s?(.*)$/.exec(line);
    if (m) items.push({ status: m[1] as PlanStatus, content: m[2]! });
    else if (line.trim()) items.push({ status: "pending", content: line.trim() });
  }
  return items;
}

/** A tool's title without the "(<server> MCP Server)" suffix agents add to MCP tools. */
export function toolTitle(title: string): string {
  return title.replace(/\s*\([^()]*\bMCP Server\)\s*$/i, "").trim() || title;
}

/** The one-character mark a tool row or a decided approval shows for its status. */
export function statusMark(entry: Pick<AssistantEntry, "kind" | "status">): string {
  if (entry.kind === "approval") {
    if (entry.status === "denied") return "✕";
    if (entry.status === "cancelled" || entry.status === "refused" || entry.status === "outdated") return "–";
    return entry.status === "pending" ? "?" : "✓";
  }
  if (entry.status === "completed") return "✓";
  if (entry.status === "failed") return "✕";
  return entry.status === "in_progress" ? "⟳" : "·";
}

/** How a decided approval reads in its one-line row. */
export function approvalLabel(status: string): string {
  switch (status) {
    case "allowed":
      return "Allowed";
    case "always":
      return "Always allowed";
    case "auto":
      return "Auto-approved";
    case "refused":
      return "Not run (Plan mode)";
    case "outdated":
      return "Not run (the project changed)";
    case "denied":
      return "Denied";
    case "cancelled":
      return "Cancelled";
    default:
      return status;
  }
}

/** Pixels from the bottom that still count as "at the bottom" (auto-scroll keeps following). */
export const STICK_PX = 24;

export function isAtBottom(el: Pick<HTMLElement, "scrollHeight" | "scrollTop" | "clientHeight">): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= STICK_PX;
}

// ------------------------------------------------------------------ history and usage

/** Token counts as the footer shows them: 950, 12k, 1.2M. */
export function formatTokens(n: number): string {
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${Math.round(n / 1000)}k`;
  return `${(n / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
}

/** The agent's context use, when it reports it ("12k / 200k"). */
export function usageLabel(usage: { used: number; size: number } | null | undefined): string | null {
  if (!usage || usage.size <= 0) return null;
  return `${formatTokens(usage.used)} / ${formatTokens(usage.size)}`;
}

/** When a past thread was last updated: the time today, else the date. `at` is in seconds since the epoch. */
export function threadDate(at: number, now: Date = new Date()): string {
  const d = new Date(at * 1000);
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
  return sameDay
    ? d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

/** A Stop the user sent: for the thread `instance` of the project opening `opening` (null: none open). */
export type PendingStop = { opening: string | null; instance: number };

/**
 * Whether the dock still shows "Stopping…" for `pending`. Stop always answers 202; only
 * the status says the thread stopped. It ends when the status of that opening no longer shows that instance
 * running: stopped, failed, or replaced by a new thread (whose instance differs), also when that status
 * arrived before the Stop's answer.
 */
export function stillStopping(pending: PendingStop | null, status: AssistantStatus | undefined, opening: string | null): boolean {
  return pending !== null && pending.opening === opening && status !== undefined && status.threadInstance === pending.instance && isRunning(status);
}

/**
 * The thread History shows to read for the picked one, or null for the live view. The current thread
 * can be read and continued only once its agent ended; while one starts, runs or stops it stays the live view.
 */
export function threadToRead(picked: string | null, status: AssistantStatus | undefined): string | null {
  return picked !== null && picked === status?.threadId && isRunning(status) ? null : picked;
}

/**
 * The conversation the next message goes on with while no agent runs, or undefined when it begins one: the
 * one on screen, however its agent ended, as History's Continue does. A thread nothing was said in yet has nothing
 * to go on with. Not only the user's messages count: a long answer can push them out of the transcript.
 */
export function threadToContinue(status: AssistantStatus | undefined): string | undefined {
  return (status?.entries.some((e) => e.kind !== "notice") && status.threadId) || undefined;
}

/**
 * Whether the next message continues the conversation on screen with an agent that does not remember it:
 * the core gives a conversation's session only to the command it came from, so an edited command counts too.
 */
export function agentForgets(status: AssistantStatus | undefined, command: readonly string[]): boolean {
  if (status === undefined || isRunning(status) || threadToContinue(status) === undefined) return false;
  return JSON.stringify(status.command) !== JSON.stringify(command);
}

/** Start and Continue require an authoritative terminal status, including after a missed event. */
export function canStartThread(status: AssistantStatus | undefined, starting: boolean): boolean {
  return !starting && (status?.state === "stopped" || status?.state === "error");
}

/**
 * Whether an `assistant.changed` event needs a new read instead of a patch of the cached status (`shown`): it
 * is for another opening than the one on screen, the cached status is of another one (its transcript must not
 * be carried over), or an event was missed (a terminal event advances the running instance once).
 */
export function needsAssistantRefresh(shown: (AssistantStatus & MaybeReadFor) | undefined, opening: string | null, event: Extract<CoreEvent, { type: "assistant.changed" }>): boolean {
  if (event.opening !== undefined && event.opening !== (opening ?? "none")) return true;
  if (shown?.readFor !== undefined && shown.readFor !== (opening ?? "none")) return true;
  const next = event.assistant;
  return shown !== undefined && isRunning(shown) && (next.state === "stopped" || next.state === "error") &&
    (shown.coreInstance !== next.coreInstance || next.threadInstance !== shown.threadInstance + 1);
}
