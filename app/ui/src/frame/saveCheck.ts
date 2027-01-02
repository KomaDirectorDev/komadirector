/**
 * What Save does for a project that already has its folder. The core writes `project.json` before it
 * answers an edit and takes the edit back when that fails, so an answered edit is on disk. Save therefore
 * sends what leaving a field would send, waits for every edit on its way, and says "Saved." only when none
 * failed and nothing is left. It does not read the file back.
 */
import type { Mutation, MutationCache } from "@tanstack/react-query";
import { type DraftSave, draftsToSave, hasQueuedEdits, onDraftsSettled } from "../state/projectDrafts.ts";

/** What Save answers: `saved` goes away by itself, `failed` is an alert, `info` stays until dismissed. */
export interface SaveNotice {
  kind: "info" | "saved" | "failed";
  text: string;
}

/** `mutationKey` of the assistant's controls: they name an opening but change no project, and may take long. */
export const ASSISTANT_MUTATION = ["assistant"] as const;
/** `mutationKey` of gap prompt saves so a newer successful save of the same gap and field supersedes an earlier failure. */
export const PROMPT_MUTATION = ["prompt"] as const;
/** `mutationKey` of gap intent saves so a successful retry for the same gap supersedes an earlier conflict failure. */
export const INTENT_MUTATION = ["intent"] as const;
/**
 * `mutationKey` of long project edits (imports, undo of an import, page splits): Save and Save as do not run their
 * timeout while one of these is pending, and start it once the last one finishes.
 */
export const LONG_EDIT_MUTATION = ["long-edit"] as const;

type AnyMutation = Mutation<unknown, Error, unknown, unknown>;

interface GapMutationVars {
  after?: unknown;
  before?: unknown;
  text?: unknown;
  negative?: unknown;
}

/** Whether a failed prompt or intent mutation was superseded by a later successful save for the same gap and fields. */
function superseded(edit: AnyMutation, all: readonly AnyMutation[]): boolean {
  const key = edit.options.mutationKey?.[0];
  if (key !== PROMPT_MUTATION[0] && key !== INTENT_MUTATION[0]) return false;
  const vars = edit.state.variables as GapMutationVars | undefined;
  const later = all.filter((other) =>
    other.mutationId > edit.mutationId
    && other.state.status === "success"
    && other.options.mutationKey?.[0] === key
    && (other.state.variables as GapMutationVars | undefined)?.after === vars?.after
    && (other.state.variables as GapMutationVars | undefined)?.before === vars?.before,
  );
  if (key === INTENT_MUTATION[0]) return later.length > 0;
  const fields = (["text", "negative"] as const).filter((field) => vars?.[field] !== undefined);
  return fields.length > 0 && fields.every((field) => later.some((other) => (other.state.variables as GapMutationVars | undefined)?.[field] !== undefined));
}

/** The project Save was asked for, and how to notice that another one is shown. */
export interface SaveCheck {
  mutations: MutationCache;
  /** The opening on screen when the user asked. */
  opening: string;
  openingNow: () => string | undefined;
  onOpeningChange: (changed: () => void) => () => void;
  /** Maximum time Save waits for edits before failing with `NO_ANSWER`; defaults to `SAVE_TIMEOUT_MS`. */
  timeoutMs?: number;
}

/**
 * `switched`: another project is shown, so nothing is said about this one. `failed`: an edit was not written.
 * `timed-out`: Save reached its limit while edits were still pending (`SAVE_NO_ANSWER`).
 * `done`: every edit was written, and `unapplied` names the drafts that are still only on screen.
 */
export type SaveOutcome =
  | { kind: "switched" }
  | { kind: "failed"; error: Error }
  | { kind: "timed-out" }
  | { kind: "done"; unapplied: string[] };

/** How often Save sends drafts typed again while it waited, before it names them instead. */
const COMMIT_ROUNDS = 3;

const asError = (reason: unknown): Error => (reason instanceof Error ? reason : new Error(String(reason)));

/**
 * How leaving a field that goes away differs from Save (leaving.ts): it waits only for what is typed and
 * for queued edits, not for others on their way (an import may take minutes and goes on without the field), and
 * only for `timeoutMs`.
 */
export interface LeaveLimits {
  timeoutMs: number;
}

/** How long Save waits for pending non-long edits before returning `timed-out` instead of staying on "Saving…". */
export const SAVE_TIMEOUT_MS = 5_000;

/** What the user is told when leaving timed out (`LeaveLimits`). */
export const NO_ANSWER = "The core did not answer in time";

/** What the user is told when Save or Save as timed out while edits were still pending. */
export const SAVE_NO_ANSWER = "Not saved yet: the core has not answered.";

/**
 * Saves the drafts that can be saved, waits for the opening's edits and reports how they ended. A draft being applied
 * by its own button counts as one being saved. With `leaving` only these count: once none is left it is
 * `done`, however other edits ended.
 */
export async function settleProjectEdits(
  { mutations, opening, openingNow, onOpeningChange, timeoutMs = SAVE_TIMEOUT_MS }: SaveCheck,
  leaving?: LeaveLimits,
): Promise<SaveOutcome> {
  /** The edits waited for: those on their way when asked, and those that start meanwhile. */
  const edits = new Set<AnyMutation>();
  const watch = (mutation: AnyMutation) => {
    const named = (mutation.state.variables as { opening?: unknown } | undefined)?.opening === opening;
    // Every project change names its opening (`InOpening` in core/queries.ts); app settings name none.
    if (named && mutation.state.status === "pending" && mutation.options.mutationKey?.[0] !== ASSISTANT_MUTATION[0]) edits.add(mutation);
  };
  const scan = () => mutations.getAll().forEach(watch);
  let wake: () => void = () => {};
  const longPending = () =>
    [...edits].some((edit) => edit.state.status === "pending" && edit.options.mutationKey?.[0] === LONG_EDIT_MUTATION[0]);
  let late = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const startTimer = (ms: number) => {
    timer = setTimeout(() => {
      late = true;
      wake();
    }, ms);
  };
  /** For Save / Save as, pauses the limit while any long edit is pending and starts it once the last one finishes. */
  const syncTimer = () => {
    if (leaving) return;
    if (longPending()) {
      if (timer !== undefined) {
        clearTimeout(timer);
        timer = undefined;
      }
    } else if (timer === undefined && !late) {
      startTimer(timeoutMs);
    }
  };
  const stops = [
    mutations.subscribe((event) => {
      if (event.mutation) watch(event.mutation);
      syncTimer();
      wake();
    }),
    onDraftsSettled(() => wake()),
    onOpeningChange(() => wake()),
  ];
  const switched = () => openingNow() !== opening;
  if (leaving) startTimer(leaving.timeoutMs);
  /** Waits until `done`, the time is up, or another opening is shown: a request of the old one may never answer. */
  const until = async (done: () => boolean): Promise<void> => {
    for (;;) {
      // A turn of the event loop first: a queued edit starts, and a draft that was saved is unregistered.
      await new Promise((resolve) => setTimeout(resolve, 0));
      scan();
      syncTimer();
      if (switched() || done() || late) return;
      await new Promise<void>((resolve) => (wake = resolve));
    }
  };
  try {
    scan();
    syncTimer();
    /** Refused drafts: one whose apply failed has nothing under way any more, but the user must hear why. */
    const refusals = new Map<DraftSave, Error>();
    for (let round = 0; round < COMMIT_ROUNDS; round += 1) {
      const commits = draftsToSave().flatMap((draft) => {
        const commit = draft.commit;
        return commit ? [{ draft, commit }] : [];
      });
      if (round > 0 && commits.length === 0) break;
      let open = commits.length;
      for (const { draft, commit } of commits) {
        void Promise.resolve()
          .then(commit)
          .catch((reason: unknown) => {
            refusals.set(draft, asError(reason));
          })
          .finally(() => {
            open -= 1;
            wake();
          });
      }
      const answered = () => open === 0 && !hasQueuedEdits();
      const settled = () => answered() && (leaving !== undefined || [...edits].every((edit) => edit.state.status !== "pending"));
      await until(settled);
      if (switched()) return { kind: "switched" };
      if (!settled()) return leaving ? { kind: "failed", error: new Error(NO_ANSWER) } : { kind: "timed-out" };
      if (leaving) {
        const left = draftsToSave();
        const refusal = left.map((draft) => refusals.get(draft)).find((error) => error !== undefined);
        if (refusal) return { kind: "failed", error: refusal };
        if (!left.some((draft) => draft.commit)) break; // all typed text is saved
      }
      const all = [...edits];
      const failed = all.find((edit) => edit.state.status === "error" && !superseded(edit, all));
      if (failed) {
        const raw = asError(failed.state.error);
        return { kind: "failed", error: [...refusals.values()].find((error) => error.cause === raw) ?? raw };
      }
      const refusal = draftsToSave().map((draft) => refusals.get(draft)).find((error) => error !== undefined);
      if (refusal) return { kind: "failed", error: refusal };
    }
    return { kind: "done", unapplied: unappliedLabels(draftsToSave().filter((draft) => !draft.leaveOnly)) };
  } finally {
    clearTimeout(timer);
    for (const stop of stops) stop();
  }
}

/** The names of `drafts` for `saveReport`, each once. */
export function unappliedLabels(drafts: readonly DraftSave[]): string[] {
  return [...new Set(drafts.map((draft) => draft.label))];
}

/** Says what is still only on screen, such as "Not applied yet, so not saved: the intent (Save intent)."; "" for nothing. */
export function unappliedText(unapplied: readonly string[]): string {
  return unapplied.length > 0 ? `Not applied yet, so not saved: ${unapplied.join(", ")}.` : "";
}

/**
 * Why the restart for an update is refused while text is kept for a project that is not open, in the words of
 * the question on quitting; null when none is. `projectChanges`: the open project has something unsaved too.
 */
export function keptTextStopsRestart(projectChanges: boolean): string | null {
  const kept = unappliedText(unappliedLabels(draftsToSave().filter((draft) => draft.quitOnly)));
  if (kept === "") return null;
  return projectChanges ? `Save or discard project changes before restarting. ${kept}` : kept;
}

/** Says how many finished jobs have results that could not be saved, and where to save them; "" for none. */
export function unsavedResultsText(unsavedJobs: number): string {
  if (unsavedJobs === 0) return "";
  return `${unsavedJobs} job ${unsavedJobs === 1 ? "result is" : "results are"} not saved. Open Jobs and choose Save results again.`;
}

/** What the user is told after `done`: "Saved." only with no draft and no job result left. */
export function saveReport(unapplied: readonly string[], unsavedJobs: number): { text: string; saved: boolean } {
  const parts: string[] = [];
  if (unapplied.length > 0) parts.push(unappliedText(unapplied));
  if (unsavedJobs > 0) parts.push(unsavedResultsText(unsavedJobs));
  return parts.length === 0 ? { text: "Saved.", saved: true } : { text: parts.join(" "), saved: false };
}
