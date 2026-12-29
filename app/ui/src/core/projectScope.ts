/**
 * Binds the UI's changes to the project opening it shows (docs/design/project-opening.md).
 *
 * The core mints an `opening` each time a project is opened (New, Open, Create, startup), keeps it across
 * Save as, and refuses a change that does not name it: no opening is 428, another one is 409. So every
 * request that may change something carries `X-Project-Opening`, captured when the user acted (`none`
 * from the empty state). An answer for a project that is no longer on screen, or one older than what is
 * shown, is not installed (`projectVerdict`); a refusal because the project changed makes the UI read the
 * open project again rather than retry with the new opening.
 */
import type { CoreClient } from "@komadirector/core-client";

type Middleware = Parameters<CoreClient["api"]["use"]>[0];

/**
 * What the scope reports, for the log: a change sent without an opening (`missing`, a programming error the
 * core refuses with 428), or one the core refused because the project changed (`stale`, with the refusal's
 * type). `request` is the method and path, never a body or a header.
 */
export type ScopeReport = (kind: "missing" | "stale", request: string, type?: string) => void;

/** The opening a change was made for: the core refuses it (409) if another one is open by then. */
export const OPENING_HEADER = "X-Project-Opening";
/** The older name of `OPENING_HEADER`, still accepted by the core. A request naming either keeps it. */
export const SESSION_HEADER = "X-Project-Session";
/** The opening of the empty state: a change made while no project was open. */
export const OPENING_NONE = "none";
/**
 * The opening of a change made before the UI knew which project is open (the first read has not answered).
 * No project has it, so the core refuses the change (409) instead of applying it to whatever is open.
 */
export const OPENING_UNKNOWN = "unknown";
/** Refuses an edit (409) unless the project is still at this revision, e.g. an import's Undo. */
export const REVISION_HEADER = "X-Project-Revision";

/** What the scope needs of a project view. */
export interface Scoped {
  opening: string;
  revision: number;
}

/**
 * The opening on screen: the project's, `none` when the UI knows no project is open, or `undefined`
 * while it does not know yet (the first read has not answered).
 */
export function openingOf(view: Scoped | null | undefined): string | undefined {
  if (view === undefined) return undefined;
  return view === null ? OPENING_NONE : view.opening;
}

/** Errors that mean the request was made for a project that is no longer the open one. */
const CHANGED = new Set(["ProjectChangedError", "NoProjectOpenError", "ProjectOpeningRequired", "DiscardNotConfirmedError"]);

/**
 * Watches the UI's changes for the project opening they name. It never fills one in: every
 * project change captures the opening from the rendered project when the user acts and carries it through
 * every dialog, prompt, loop and follow-up step (`InOpening` in queries.ts), so a request that goes out
 * after a switch is refused instead of applied to the project open by then. App-wide writes (connections,
 * app settings, runtime environment) name none and need none.
 *
 * A change the core refuses for naming no opening (428) is reported as `missing`: a programming error.
 * When the core refuses a change because the project changed (409 `ProjectChangedError`, or
 * `NoProjectOpenError` after a Close), `onStale` runs so the UI reads the open project again. The
 * refusal still reaches the caller; nothing is retried with the newer opening.
 */
export function projectScope(onStale: () => void = () => {}, report: ScopeReport = () => {}): Middleware {
  return {
    async onResponse({ request, response }) {
      if (request.method === "GET" || request.method === "HEAD") return response;
      if (response.status !== 409 && response.status !== 428) return response;
      const type = await errorType(response);
      const what = `${request.method} ${new URL(request.url).pathname}`;
      if (response.status === 428 && type === "ProjectOpeningRequired") report("missing", what);
      if (type !== null && CHANGED.has(type)) {
        report("stale", what, type);
        onStale();
      }
      return response;
    },
  };
}

/** The error type of a core refusal, without consuming the body the caller reads. */
async function errorType(response: Response): Promise<string | null> {
  try {
    const body = (await response.clone().json()) as { error?: { type?: unknown } } | null;
    return typeof body?.error?.type === "string" ? body.error.type : null;
  } catch {
    return null;
  }
}

/**
 * The header for a request made in the opening `origin`, captured when the user acted:
 * `none` when no project was open, so the core refuses it if one has been opened since.
 */
export function openingHeader(origin: string | null | undefined): Record<string, string> {
  return { [OPENING_HEADER]: origin ?? OPENING_NONE };
}


/** The latest transition the UI saw: the sequence number it took and the opening it moved to. */
export interface Transition {
  seq: number;
  to: string;
}

/** What to do with a project response: show it, keep what is shown, or read the open project again. */
export type ProjectVerdict = "install" | "keep" | "reread";

/**
 * The one rule for whether a project response may replace what is shown: a read of
 * `/project`, an edit's answer and a lifecycle answer (New, Open, Create, Close) alike. Every such request
 * takes a number from one sequence when it goes out (`startedAt`), and so does every transition the UI sees
 * (`last`: a `project.changed` naming the opening it replaced, or an install of another opening).
 * - `reread` for an answer that names a retired opening (one a transition replaced; never `none`): the
 *   project it shows is no longer open, so it is never installed, not even as the first state;
 * - `reread` when a transition to another opening than the answer's happened after the request went out:
 *   the answer describes the state before it (this covers an empty state, `none`, read before New);
 * - `keep` for an older revision of the opening shown (answers can arrive out of order);
 * - `install` otherwise, including the first answer and a live opening the UI has not seen a transition to.
 */
export function projectVerdict(
  shown: Scoped | null | undefined,
  answer: Scoped | null,
  startedAt: number,
  last: Transition | undefined,
  retired: boolean,
): ProjectVerdict {
  if (retired) return "reread";
  if (last !== undefined && last.seq > startedAt && last.to !== openingOf(answer)) return "reread";
  if (shown && answer && shown.opening === answer.opening && answer.revision < shown.revision) return "keep";
  return "install";
}

/**
 * Whether the opening `shown` is not open any more, by the opening the core names in `/health` (`open`).
 * `startedAt` is the number the question took and `last` the latest transition: an answer from before a transition says
 * nothing about what is shown since.
 */
export function shownIsOver(shown: Scoped, open: string, startedAt: number, last: Transition | undefined): boolean {
  if (last !== undefined && last.seq > startedAt) return false;
  return open !== shown.opening;
}

/** A read of the project failed, and the project on screen is not the open one any more: it must not stay there. */
export class ProjectOverError extends Error {
  override readonly name = "ProjectOverError";

  /** `reason` is why the read failed; its message is the one shown. */
  constructor(reason: unknown) {
    super(reason instanceof Error ? reason.message : String(reason), { cause: reason });
  }
}

/** What the window shows below the top bar. `failed`: the read error, beside a workspace or in its place. */
export interface ProjectScreen {
  body: "loading" | "error" | "none" | "workspace";
  failed: Error | null;
}

/**
 * What to show for the project query. Once a project was read, a failing later read never takes its workspace
 * away: what is typed there is nowhere else. Only without a project, or when it is not open any more, the error replaces it.
 */
export function projectScreen({ data, error }: { data: Scoped | null | undefined; error: Error | null }): ProjectScreen {
  if (error) return { body: data && !(error instanceof ProjectOverError) ? "workspace" : "error", failed: error };
  if (data === undefined) return { body: "loading", failed: null };
  return { body: data === null ? "none" : "workspace", failed: null };
}
