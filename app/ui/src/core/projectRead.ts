/**
 * Reads the open project of a core and decides which answers may be shown: the request sequence, the admission rule's
 * state and the read `useProject` makes. Without React, so that the read is tested with a fake client.
 */
import { type CoreClient, CoreError, call } from "@komadirector/core-client";
import type { QueryClient } from "@tanstack/react-query";
import { type CoreKey, coreKey, keys } from "./coreLaunch.ts";
import { OPENING_NONE, ProjectOverError, type ProjectVerdict, type Transition, openingOf, projectVerdict, shownIsOver } from "./projectScope.ts";

const fetchProject = (client: CoreClient) => call(client.api.GET("/project"));

/** The open project as the client returns it (openapi-fetch widens some schema details, such as tuples). */
export type ProjectView = Awaited<ReturnType<typeof fetchProject>>;

/**
 * Each core's project request sequence. Every request whose answer may replace the
 * project on screen (a read of `/project`, an edit, New, Open, Create, Close) takes the next number when it
 * goes out (`beginProjectRequest`), and every transition the UI sees takes one too (`noteTransition`): a
 * `project.changed` naming the opening it replaced, or an install of another opening. `admitProject` is the
 * one place that compares them (`projectVerdict`); retired openings are kept here as well.
 */
interface ProjectSequence {
  next: number;
  last: Transition | undefined;
  /** Openings replaced while this UI watched (never `none`, which every empty state shares). */
  retired: Set<string>;
}

const sequences = new Map<CoreKey, ProjectSequence>();

function sequenceOf(core: CoreKey): ProjectSequence {
  let sequence = sequences.get(core);
  if (!sequence) sequences.set(core, (sequence = { next: 0, last: undefined, retired: new Set() }));
  return sequence;
}

/** The number a project request takes when it goes out. */
export function beginProjectRequest(core: CoreKey): number {
  return (sequenceOf(core).next += 1);
}

/** A transition from `previous` to `next`: it takes a number, and `previous` is retired (never `none`). */
export function noteTransition(core: CoreKey, previous: string | undefined, next: string): void {
  if (previous === next) return;
  const sequence = sequenceOf(core);
  sequence.next += 1;
  sequence.last = { seq: sequence.next, to: next };
  if (previous !== undefined && previous !== OPENING_NONE) sequence.retired.add(previous);
}

/** Whether a transition has replaced `opening`. */
export function isRetiredOpening(core: CoreKey, opening: string): boolean {
  return sequenceOf(core).retired.has(opening);
}

/** Whether `view` names an opening a transition has replaced (never the empty state, `none`). */
function isRetired(core: CoreKey, view: ProjectView | null | undefined): boolean {
  const opening = openingOf(view);
  return opening !== undefined && opening !== OPENING_NONE && isRetiredOpening(core, opening);
}

/**
 * The one decision whether a project response may be installed: `what` names the kind
 * for the log. An install of another opening is a transition, so the opening it replaces is retired.
 */
export function admitProject(core: CoreKey, shown: ProjectView | null | undefined, answer: ProjectView | null, startedAt: number, what: string): ProjectVerdict {
  const verdict = projectVerdict(shown, answer, startedAt, sequenceOf(core).last, isRetired(core, answer));
  const opening = openingOf(answer) ?? OPENING_NONE;
  if (verdict === "install") {
    const now = openingOf(shown);
    if (now !== undefined) noteTransition(core, now, opening);
  } else {
    console.info(`project: ${what} for ${opening} came after ${openingOf(shown) ?? "unknown"} was shown; ${verdict === "keep" ? "kept" : "reading again"}`);
  }
  return verdict;
}

/** How many times one read of `/project` asks again while its answer is not admitted (a retired opening). */
const PROJECT_READ_ATTEMPTS = 5;

/**
 * How long a failed read waits for `/health`. The error, the query's retry and a save that waits for the read come only
 * after it, so a core that does not answer must not hold them up.
 */
const HEALTH_LIMIT_MS = 1_000;

/**
 * Whether the project on screen is not open any more, asked when a read of `/project` failed. The transition can
 * have been missed (the event connection was gone), so the core is asked which opening it has; one it does not name is
 * retired like by any transition. When that fails too or takes too long, what is shown stays: its saves still name its opening.
 */
async function projectOver(queryClient: QueryClient, client: CoreClient): Promise<boolean> {
  const core = coreKey(client);
  const shown = () => queryClient.getQueryData<ProjectView | null>(keys.project(core));
  if (!shown()) return false;
  if (isRetired(core, shown())) return true;
  const askedAt = beginProjectRequest(core);
  const open = await call(client.api.GET("/health", { signal: AbortSignal.timeout(HEALTH_LIMIT_MS) })).then((health) => health.opening, () => undefined);
  const now = shown();
  if (now && open !== undefined && shownIsOver(now, open, askedAt, sequenceOf(core).last)) noteTransition(core, now.opening, open);
  return isRetired(core, now);
}

/** One read of the open project for `useProject`; it fails with a `ProjectOverError` when the project shown is not open any more. */
export async function readOpenProject(queryClient: QueryClient, client: CoreClient): Promise<ProjectView | null> {
  try {
    return await readProject(queryClient, client);
  } catch (error) {
    const over = await projectOver(queryClient, client);
    console.warn(`project: a read failed (${error instanceof CoreError ? error.type : "no answer"}); ${over ? "the project shown is not open any more" : "what was read before stays"}`);
    throw over ? new ProjectOverError(error) : error;
  }
}

/** Reads `/project` until an answer is admitted. */
async function readProject(queryClient: QueryClient, client: CoreClient): Promise<ProjectView | null> {
  const core = coreKey(client);
  for (let attempt = 1; ; attempt += 1) {
    const startedAt = beginProjectRequest(core);
    let answer: ProjectView | null;
    try {
      answer = await fetchProject(client);
    } catch (e) {
      if (!(e instanceof CoreError && e.type === "NoProjectOpenError")) throw e;
      answer = null;
    }
    const shown = queryClient.getQueryData<ProjectView | null>(keys.project(core));
    const verdict = admitProject(core, shown, answer, startedAt, "a read");
    if (verdict === "install") return answer;
    if (verdict === "keep") return shown ?? null;
    if (attempt >= PROJECT_READ_ATTEMPTS) {
      console.warn(`project: no admissible answer after ${attempt} reads`);
      throw new Error("The open project could not be read.");
    }
  }
}
