import { useLayoutEffect, useRef } from "react";

/** How Save treats editor state that is not in the project yet. */
export interface DraftSave {
  /** What the user is told is not saved, such as "the intent (Save intent)": its name and the button that applies it. */
  label: string;
  /**
   * Saves the draft the way leaving its field does. Without it, Save only names the draft: applying it is the
   * user's step (it may remove cuts, or needs a job). While that step is under way (`applying`), this waits for it.
   */
  commit?: (() => Promise<unknown> | void) | undefined;
  /** The user's step under way, if any (`applyTracker`): it is waited for like typed text being saved. */
  applying?: () => Promise<unknown> | undefined;
  /**
   * What the draft holds, compared item by item (`Object.is`), so leaving can tell whether it is still what the
   * user was told about. It must change whenever the user would lose something else.
   */
  content?: readonly unknown[];
  /** What it is typed or painted for: the ends of its gaps, or the image of its timeline item. */
  about?: readonly string[] | undefined;
  /** Showing another gap or the flipbook in Fill drops it too, not only leaving the workspace (a mask, a key offset). */
  gapOnly?: boolean;
  /**
   * Lives beside the workspaces (such as the assistant message box): switching workspace, gap or page
   * keeps it, and only leaving the project (New, Open, Close, quit) loses it. Restart core loses it too, unless it is `leaveOnly`.
   */
  projectOnly?: boolean;
  /**
   * Not project content (such as an unsent assistant chat message): Save and direct Save as do not
   * mention it, and only leaving the project names it. Restart core does not: it is kept for the project that opens
   * again.
   */
  leaveOnly?: boolean;
  /**
   * Only quitting loses it: it belongs to a project that is not open (an assistant message kept in memory), or the
   * core has it already but it may not be on disk yet. Unlike the other flags it may change while the draft stays
   * registered, so a stop that named the draft still counts.
   */
  quitOnly?: boolean | undefined;
}

/** Something a plugin is making for the user that only this page can put into the project: no notice names it. */
export interface PluginWork {
  /** What it is made for, as in `DraftSave.about`. */
  about: readonly string[];
  /** The updater restarts without asking about it. */
  restarts?: boolean;
}

/** One draft: `save` for editor state, `work` for what a plugin is making, `edit` for an edit whose request is queued or on its way. */
interface Draft {
  save?: DraftSave;
  work?: PluginWork;
  edit: boolean;
}

const drafts = new Set<Draft>();
const listeners = new Set<() => void>();

function add(draft: Draft): () => void {
  drafts.add(draft);
  return () => {
    if (drafts.delete(draft)) settled();
  };
}

/** Tells `onDraftsSettled` that something may no longer be lost. */
function settled(): void {
  for (const changed of listeners) changed();
}

/** Track a project edit until its queued save settles, including time spent waiting to start. */
export function trackProjectEdit(): () => void {
  return add({ edit: true });
}

/** Register editor state until the returned function is called. Without `save`, Save does not mention it. */
export function registerDraft(save?: DraftSave): () => void {
  return add({ edit: false, ...(save && { save }) });
}

/** Register what a plugin is making until the returned function is called. */
export function registerWork(work: PluginWork): () => void {
  return add({ edit: false, work });
}

/** Builds the live-reading `DraftSave` wrapper registered by `useProjectDraft`, preserving its scope flags. */
export function wrapDraft(latest: { readonly current: DraftSave | undefined }): DraftSave {
  return {
    get label() {
      return latest.current?.label ?? "";
    },
    // Read when asked, not when registered: an apply starts and ends while the draft stays registered.
    get commit() {
      return latest.current?.commit ?? (latest.current?.applying?.() && (() => latest.current?.applying?.()));
    },
    get content() {
      return latest.current?.content ?? [];
    },
    get about() {
      return latest.current?.about;
    },
    get quitOnly() {
      return latest.current?.quitOnly;
    },
    ...(latest.current?.gapOnly && { gapOnly: true }),
    ...(latest.current?.projectOnly && { projectOnly: true }),
    ...(latest.current?.leaveOnly && { leaveOnly: true }),
  };
}

/**
 * Register editor state that lives only in the renderer and would be lost on restart. `save` says what Save
 * does about it; what a plugin is still making is no draft but `usePluginWork`.
 */
export function useProjectDraft(dirty: boolean, save: DraftSave): void {
  // The text and the closure change with every render; the registered draft always uses the latest.
  const latest = useRef(save);
  useLayoutEffect(() => {
    latest.current = save;
  });
  useLayoutEffect(() => {
    if (!dirty) return;
    return registerDraft(wrapDraft(latest));
  }, [dirty]);
  const { quitOnly } = save;
  useLayoutEffect(() => {
    if (dirty && quitOnly) settled(); // from now on a switch does not lose it
  }, [dirty, quitOnly]);
}

/** Register what a plugin is making for the gaps between `about`, while there are any. */
export function usePluginWork(about: readonly string[], restarts = false): void {
  const places = JSON.stringify(about); // a new list with every render
  useLayoutEffect(() => {
    const made = JSON.parse(places) as string[];
    if (made.length === 0) return;
    return registerWork({ about: made, restarts });
  }, [places, restarts]);
}

/** The applies of one editor under way: what its own button sent and the core has not answered. */
export interface ApplyTracker {
  /**
   * Counts `work` as under way until it settles, and hands it back. It must settle only after the draft it applied
   * is unregistered (`flushSync`), and fail when it was not applied: whoever waits looks at the drafts right after.
   */
  track<T>(work: Promise<T>): Promise<T>;
  /** Settles when everything under way has, and fails when one failed; undefined with nothing under way. */
  pending(): Promise<unknown> | undefined;
}

/** A tracker for one editor, kept in its state; `pending` is the `applying` of its draft. */
export function applyTracker(): ApplyTracker {
  const running = new Set<Promise<unknown>>();
  return {
    track: (work) => {
      const tracked = work.finally(() => running.delete(tracked));
      running.add(tracked);
      return tracked;
    },
    pending: () => {
      if (running.size === 0) return undefined;
      const all = Promise.all(running);
      all.catch(() => undefined); // asked only whether something is under way: its failure is the editor's to show
      return all;
    },
  };
}

/**
 * Whether anything of the open project is not saved in it yet; the updater does not restart then. Text kept for a
 * project that is not open (`quitOnly`) is not counted: the updater names it itself (`keptTextStopsRestart`).
 */
export function hasProjectDrafts(): boolean {
  return [...drafts].some((draft) => !draft.save?.quitOnly && !draft.work?.restarts);
}

/** Whether an edit is still queued or on its way (`trackProjectEdit`). */
export function hasQueuedEdits(): boolean {
  return [...drafts].some((draft) => draft.edit);
}

/** The drafts Save has to deal with now. */
export function draftsToSave(): DraftSave[] {
  return [...drafts].flatMap((draft) => (draft.save ? [draft.save] : []));
}

/** Whether something not saved, or still being made by a plugin, is about one of `places`, so that taking those away would lose it. */
export function hasDraftAbout(places: ReadonlySet<string>): boolean {
  return [...drafts].some(({ save, work }) => (save?.about ?? work?.about)?.some((place) => places.has(place)));
}

/** The drafts at one moment, with what each one held and whether only quitting would have lost it. */
export type DraftSnapshot = ReadonlyMap<DraftSave, { content: readonly unknown[]; quitOnly: boolean }>;

/** What is on screen and not in the project now, to compare with later (`draftsChangedSince`). */
export function draftSnapshot(): DraftSnapshot {
  return new Map(draftsToSave().map((draft) => [draft, { content: draft.content ?? [], quitOnly: draft.quitOnly === true }]));
}

/**
 * The drafts that are new, hold something else, or can be lost by more than quitting, since `snapshot`. One that was
 * saved or dropped is not in it.
 */
export function draftsChangedSince(snapshot: DraftSnapshot): DraftSave[] {
  return draftsToSave().filter((draft) => {
    const before = snapshot.get(draft);
    const now = draft.content ?? [];
    if (before === undefined || (before.quitOnly && !draft.quitOnly)) return true;
    return before.content.length !== now.length || now.some((item, i) => !Object.is(item, before.content[i]));
  });
}

/** Calls `changed` whenever a draft or a queued edit is gone, or only quitting loses a draft from now on. */
export function onDraftsSettled(changed: () => void): () => void {
  listeners.add(changed);
  return () => {
    listeners.delete(changed);
  };
}
