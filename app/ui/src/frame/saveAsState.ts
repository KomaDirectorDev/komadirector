/**
 * Shared Save as progress UI state: tracks whether a Save as move/copy is in flight and its
 * latest file/byte progress from `project.save_progress` events. Kept separate from
 * `projectCommands.ts` so `core/queries.ts` can feed WebSocket events into it without a circular
 * dependency.
 */
import { create } from "zustand";

/** File and byte progress of an active Save as copy. */
export interface SaveAsProgress {
  done: number;
  total: number;
  copiedBytes: number;
  totalBytes: number;
}

interface SaveAsState {
  /** True while Save as is moving or copying the project folder (either started locally or reported by the core). */
  saving: boolean;
  /** True while this page's own Save as command is in flight. */
  localSaving: boolean;
  /** True while the core's event stream (`hello` or `project.save_progress`) reports an active Save as. */
  remoteSaving: boolean;
  progress: SaveAsProgress | null;
  /**
   * The core's `SaveAsView.warning` for the last Save as made here: the project was saved, but a step
   * after that failed (such as removing the untitled copy). Shown until dismissed or the next Save as.
   */
  warning: string | null;
}

/** Zustand store tracking an active Save as operation, its copy progress and its warning. */
export const useSaveAsState = create<SaveAsState>(() => ({
  saving: false,
  localSaving: false,
  remoteSaving: false,
  progress: null,
  warning: null,
}));

/** Marks a Save as started from this page as in flight until `endLocalSaveAs` runs. */
export function beginLocalSaveAs(): void {
  useSaveAsState.setState({ localSaving: true, saving: true, progress: null, warning: null });
}

/**
 * Ends this page's in-flight Save as command and records any post-commit `warning`.
 * Pass `keepRemote: true` when the request was refused because another Save as is already running.
 */
export function endLocalSaveAs(warning: string | null, keepRemote = false): void {
  useSaveAsState.setState((s) => {
    const remoteSaving = keepRemote ? s.remoteSaving : false;
    return {
      localSaving: false,
      remoteSaving,
      saving: remoteSaving,
      progress: remoteSaving ? s.progress : null,
      warning,
    };
  });
}

/**
 * Reconciles Save as busy state from a WebSocket `hello` event.
 * Restores active progress on reconnect or page reload, and clears stale remote busy state when the
 * copy finished while disconnected, without clearing an in-flight local Save as request.
 */
export function applySaveAsHello(progress: SaveAsProgress | null): void {
  if (progress !== null) {
    useSaveAsState.setState({ remoteSaving: true, saving: true, progress });
    return;
  }
  useSaveAsState.setState((s) => ({
    remoteSaving: false,
    saving: s.localSaving,
    progress: s.localSaving ? s.progress : null,
  }));
}

/** Applies a `project.save_progress` event from the core event stream. */
export function applySaveAsProgress(active: boolean, progress: SaveAsProgress | null): void {
  if (active) {
    useSaveAsState.setState({ remoteSaving: true, saving: true, progress });
    return;
  }
  useSaveAsState.setState((s) => ({
    remoteSaving: false,
    saving: s.localSaving,
    progress: null,
  }));
}

/**
 * Returns true when a `project.save_progress` event for a retired opening should be ignored.
 * Inactive events are never ignored, so switching openings before an inactive event arrives cannot
 * leave `remoteSaving` stuck true until the next `hello`.
 */
export function shouldIgnoreSaveProgress(retired: boolean, active: boolean): boolean {
  return active && retired;
}

/** Human-readable status text while Save as is copying or moving the project. */
export function saveAsProgressText(progress: SaveAsProgress | null): string {
  if (!progress || progress.total <= 0) return "Saving…";
  if (progress.totalBytes > 0) {
    const pct = Math.min(100, Math.floor((progress.copiedBytes / progress.totalBytes) * 100));
    return `Saving… ${progress.done} / ${progress.total} (${pct}%)`;
  }
  return `Saving… ${progress.done} / ${progress.total}`;
}
