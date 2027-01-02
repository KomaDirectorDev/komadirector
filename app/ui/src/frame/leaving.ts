/**
 * Keeps what is on screen but not in the project from going away without a word. A gap prompt or a
 * timeline length is saved when its field is left, but a field removed by a menu command, a shortcut or the end
 * of the app is never left. An intent, page splits, a mask and a key offset are applied by a button of their own.
 * So everything that removes them goes through `leave`: a workspace switch (`setWorkspace` in state/ui.ts), another
 * gap, the flipbook, another page and the grid within one (`ViewMove` there), New, Open, Recent and Close
 * (projectCommands.ts), closing the window or quitting (`window.closing`), and Restart core in Settings.
 *
 * Typed text is saved first, and what its button is applying already is waited for alike. When that fails, or something is not applied, the user stays and is told what would
 * be lost; nothing is applied for them. Doing the same again leaves without it, so a full disk or a core that does
 * not answer never keeps the user in. "The same again" is a new action of the user to the same place, made while
 * the reason is on screen and with nothing changed since: not a held key, another place, the assistant or a drop.
 *
 * New, Open, Close, closing the window and quitting stop in the same way for job results that could not be saved
 *: only the running app can save them again, and only while their project is open. They are not drafts: the request names them itself (`LeaveRequest.results`).
 */
import { useEffect, useRef } from "react";
import {
  type DraftSave, type DraftSnapshot, draftSnapshot, draftsChangedSince, draftsToSave, hasQueuedEdits, onDraftsSettled,
} from "../state/projectDrafts.ts";
import { type SaveNotice, type SaveOutcome, unappliedLabels, unappliedText, unsavedResultsText } from "./saveCheck.ts";

/** How long leaving waits for the text to be saved before it stops and says so. A queued intent waits as long for the one before it. */
export const LEAVE_TIMEOUT_MS = 5_000;
/** The same when the user asks again: the text gets one more chance, but the user wants to go. */
const AGAIN_TIMEOUT_MS = 1_000;
/** Asking again counts only this long after the reason came up: a double click is over before one can read it. */
const AGAIN_AFTER_MS = 1_000;
/** A command from the menu can arrive this long after the key event that caused it, also when the key is up again. */
const REPEAT_ARRIVES_MS = 500;
/** Keys that only change what another key does. */
const MODIFIERS: ReadonlySet<string> = new Set(["Control", "Alt", "AltGraph", "Shift", "Meta"]);
/** A save that takes longer than this shows "Saving…"; most are over before it could be read. */
const SAVING_SHOWN_AFTER_MS = 300;

/** Ends the reason of every stop that asking again would pass. */
export const DO_IT_AGAIN = "Do it again to leave without saving it.";
/** What to do again, by what was asked for. Only what ends the project loses job results. */
const AGAIN: Partial<Record<LeaveKind, string>> = { new: "Choose New again", open: "Choose the same project command again", close: "Close again", quit: "Close again", restart: "Choose Restart core again" };
/**
 * Ends the reason of a stop for `lost` things, `results` of them job results. With those it names the command: after
 * "choose Save results again", "do it again" would read as saving them.
 */
export function askAgainText(kind: LeaveKind, lost: number, results: number): string {
  if (results === 0) return DO_IT_AGAIN;
  return `${AGAIN[kind] ?? "Do the same again"} to leave without saving ${lost === 1 ? "it" : "them"}.`;
}
/** The same for the assistant or a file drop, which cannot ask again. */
const STAYS_OPEN = "This screen stays open to keep it.";

/** What takes the fields away. `view`: a move within the workspace on screen, such as to another gap. */
export type LeaveKind = "workspace" | "view" | "new" | "open" | "close" | "quit" | "restart";

/** Whether the project stays open: then an edit the core did not take yet still arrives. */
export function keepsProject(kind: LeaveKind): kind is "workspace" | "view" {
  return kind === "workspace" || kind === "view";
}

/** Something that removes what is on screen. Exactly one of `go` and `stay` is called. */
export interface LeaveRequest {
  kind: LeaveKind;
  /** Where it leads: asking again counts only for the same place. It can hold a path, so it is never logged. */
  to: string;
  /** Asked for by the user: only then does asking again give anything up. False for the assistant and a file drop. */
  byUser: boolean;
  /** Whether it would lose `draft`; left out, it loses every draft. */
  loses?: (draft: DraftSave) => boolean;
  /**
   * Whether a question follows that names what is not applied and lets the user stay (an untitled project): then
   * only text that could not be saved stops it here, so the user is not stopped twice for the same.
   */
  asksNext?: () => boolean;
  /**
   * Ids of the jobs whose results could not be saved and would be lost: read again whenever it matters, so results
   * saved meanwhile no longer count and new ones do. Left out, it loses none.
   */
  results?: () => readonly string[];
  /** What the user already gave up for this request: it goes on while nothing else is on screen. */
  givenUp?: Told | null;
  /** Said before the reason, and which project the notice is about when that is not drawn yet. */
  after?: { text: string; about: NoticeAbout };
  go: () => unknown;
  stay?: () => void;
}

/** The project a notice belongs to; it is shown only with that one. */
export type NoticeAbout = { opening: string; untitled: boolean };

interface Ports {
  /** Saves what is typed in the project of `opening`, waiting for at most `timeoutMs`. */
  settle: (opening: string, timeoutMs: number) => Promise<SaveOutcome>;
  shownOpening: () => string;
  setNotice: (notice: SaveNotice | null, about?: NoticeAbout) => void;
  /** The notice set last, unless it was dismissed. */
  shownNotice: () => SaveNotice | null;
  /** Another project was opened while the text was being saved: the request was not for that one. */
  onStale: (kind: LeaveKind) => void;
}

/** What the user was told would be lost. */
export interface Told {
  drafts: DraftSnapshot;
  /** Ids of the jobs whose results are not saved. */
  results: readonly string[];
}

/** A stop the user was told about: what may be given up by doing the same again. */
interface Stop extends Told {
  to: string;
  opening: string;
  at: number;
  notice: SaveNotice;
  /** What the notice is about: the drafts the request would have lost. */
  lost: DraftSave[];
  /** The results it would lose now (`LeaveRequest.results`). */
  resultsNow: () => readonly string[];
}

/** A request waiting for its text to be saved. `agreed`: what the user gives up, having asked again. */
interface Asked extends LeaveRequest {
  agreed: Told | null;
  end: { resolve: () => void; reject: (reason: unknown) => void };
}

/** The drafts `request` would lose. Text kept for a project that is not open only goes with the app. */
const lostBy = (request: Pick<LeaveRequest, "kind" | "loses">) =>
  draftsToSave().filter((draft) => (request.kind === "quit" || !draft.quitOnly) && (request.loses?.(draft) ?? true));
/** The typed ones, which Save would save, and those being applied; the others only get named. */
const typedOnes = (drafts: DraftSave[]) => drafts.filter((draft) => draft.commit !== undefined);
/** Whether `snapshot` still covers everything on screen that is not in the project. */
const covers = (snapshot: DraftSnapshot | null | undefined) => !!snapshot && draftsChangedSince(snapshot).length === 0;

/** The job results `request` would lose. Before a question about an untitled project none: Save as asks again after it. */
const resultsLostBy = (request: Pick<LeaveRequest, "results" | "asksNext">) => (request.asksNext?.() ? [] : (request.results?.() ?? []));
/** Whether everything that would be lost now, `results` included, is what the user was `told`. */
export const coversAll = (told: Told | null, results: readonly string[]): told is Told =>
  told !== null && covers(told.drafts) && results.every((id) => told.results.includes(id));

/**
 * Whether `kind` could lose something now. A queued timeline edit goes on after a workspace switch, but the core
 * refuses it once another project is open.
 */
export function wouldLose(kind: LeaveKind): boolean {
  return lostBy({ kind }).length > 0 || (!keepsProject(kind) && hasQueuedEdits());
}

/** Starts the log line that says why the page held back a closing window; the UI tests read it. */
export const CLOSE_HELD_LOG = "leave: the close is held back by ";

/** What can hold back a window that closes: whether each is so now. */
export interface CloseState {
  /** An untitled project the user made something in. */
  unsavedProject: boolean;
  /** Something typed or not applied (`wouldLose`). */
  unsavedInput: boolean;
  /** A setting the core has not answered yet; the page writes one by itself when it first shows a project. */
  settingsOnTheirWay: boolean;
  unfinishedJobs: boolean;
  /** Job results that could not be saved. */
  unsavedResults: boolean;
}

/** The names, for the log, of everything in `state` that holds back a closing window: none lets it close. */
export function closeHeldBy(state: CloseState): string[] {
  const names: Record<keyof CloseState, string> = {
    unsavedProject: "an untitled project with content",
    unsavedInput: "input that is not saved",
    settingsOnTheirWay: "settings on their way",
    unfinishedJobs: "unfinished jobs",
    unsavedResults: "job results that are not saved",
  };
  return (Object.keys(names) as (keyof CloseState)[]).filter((key) => state[key]).map((key) => names[key]);
}

/** Why `request` cannot go on without losing something, or null when it can. `outcome`: how saving the text ended. */
export function reasonToStay(request: Pick<LeaveRequest, "kind" | "loses" | "asksNext" | "results">, outcome: SaveOutcome | null): string | null {
  const lost = lostBy(request);
  // Within the project only what is on screen is lost; the others lose also an edit the core did not take yet.
  if (lost.length === 0 && keepsProject(request.kind)) return null;
  const results = unsavedResultsText(resultsLostBy(request).length);
  if (outcome?.kind === "failed") {
    const left = unappliedLabels(lost);
    const named = left.length > 0 ? ` Still only on screen: ${left.join(", ")}.` : "";
    return `Not saved: ${outcome.error.message.replace(/\.$/, "")}.${named}${results && ` ${results}`}`;
  }
  if (request.asksNext?.()) return null;
  // Not applied, half typed, or typed on faster than it was saved; then job results that are not saved.
  return [unappliedText(unappliedLabels(lost)), results].filter(Boolean).join(" ") || null;
}

/** What `useLeaving` gives the project commands. */
export interface Leaving {
  /**
   * Does what is asked once nothing would be lost unsaid, at once when there is nothing. Settles when the request
   * was carried out or stopped, and fails when `go` does.
   */
  leave: (request: LeaveRequest) => Promise<void>;
  /** Whether a request for the project on screen waits for its text to be saved. */
  waiting: () => boolean;
  /**
   * Something else stopped a request to `to` with `notice`: doing it again counts as after a stop of `leave`.
   * `results`: the job results the notice names, read as in `LeaveRequest`.
   */
  stoppedBy: (to: string, opening: string, notice: SaveNotice, results: () => readonly string[]) => void;
  /** Tell it when the unsaved job results may have changed: a notice about results saved since goes away. */
  resultsChanged: () => void;
  /** Clears `notice` once every currently registered project draft has settled (reuses `endWhenSettled`). */
  clearWhenSettled: (notice: SaveNotice) => void;
}

/** `leave`, the one way out of what is on screen. */
export function useLeaving(ports: Ports): Leaving {
  const latest = useRef(ports);
  latest.current = ports;
  /** The wait under way and what happens after it. The user's last request wins. */
  const wait = useRef<{ opening: string; asked: Asked } | null>(null);
  /** The user's request that was stopped last. */
  const stopped = useRef<Stop | null>(null);
  /** Takes the last notice away if what it is about is settled; null when no notice waits for that. */
  const endIfSettled = useRef<(() => void) | null>(null);
  /**
   * The repeats of a held key: they ask for nothing new, whatever command they cause. A modifier repeats too while
   * it is held, but causes no command: the key pressed with it decides, and pressed anew it is a new action.
   */
  const repeat = useRef({ held: false, at: 0 });
  useEffect(() => {
    const down = (event: KeyboardEvent) => {
      if (!MODIFIERS.has(event.key)) repeat.current = event.repeat ? { held: true, at: Date.now() } : { held: false, at: 0 };
    };
    const up = () => (repeat.current = { ...repeat.current, held: false }); // no key-up reaches a window left meanwhile
    // Capture: a field that handles the key itself does not hide it.
    window.addEventListener("keydown", down, true);
    window.addEventListener("keyup", up, true);
    window.addEventListener("blur", up);
    return () => {
      window.removeEventListener("keydown", down, true);
      window.removeEventListener("keyup", up, true);
      window.removeEventListener("blur", up);
    };
  }, []);
  const byHeldKey = () => repeat.current.held || Date.now() - repeat.current.at < REPEAT_ARRIVES_MS;

  /** The last stop, if its reason is still on screen and names everything that would be lost. */
  function standingStop(opening: string): Stop | null {
    const last = stopped.current;
    return last && last.opening === opening && latest.current.shownNotice() === last.notice && coversAll(last, last.resultsNow()) ? last : null;
  }

  function go(asked: Asked): void {
    // Another gap keeps an intent that stopped a workspace switch: that reason stays true, and on screen.
    const lost = new Set(lostBy(asked));
    const kept = new Set(draftsToSave().filter((draft) => !lost.has(draft)));
    const standing = stopped.current;
    // So do job results that are not saved: a move within the project loses none.
    const keepsResults = keepsProject(asked.kind) && standing !== null && standing.resultsNow().some((id) => standing.results.includes(id));
    if (standing && !keepsResults && !standing.lost.some((draft) => kept.has(draft))) {
      latest.current.setNotice(null); // its reason was about something given up, applied or saved
      stopped.current = null;
    }
    // Called now, not a turn later: with nothing to lose, nothing changes for the user.
    void new Promise((done) => done(asked.go())).then(() => asked.end.resolve(), asked.end.reject);
  }

  function stay(asked: Asked): void {
    asked.stay?.();
    asked.end.resolve();
  }

  /**
   * Tells the user why `asked` is not carried out. `before`: the stop that stood when it was asked. `waited`: its
   * reason was off the screen meanwhile, so the time to read it starts over.
   */
  function stop(asked: Asked, opening: string, reason: string, before: Stop | null, waited: boolean): void {
    // The reason can quote paths: it is shown, not logged.
    console.info(`leave: ${asked.kind} stopped${asked.byUser ? "" : " (not asked by the user)"}: something is not saved or applied`);
    if (!asked.byUser && before && covers(before.drafts)) {
      // What the user was told stays true, and stays theirs to answer.
      stopped.current = waited ? { ...before, at: Date.now() } : before;
      latest.current.setNotice(before.notice);
    } else {
      const lost = lostBy(asked);
      const results = resultsLostBy(asked);
      const again = askAgainText(asked.kind, unappliedLabels(lost).length + results.length, results.length);
      const text = [asked.after?.text, reason, asked.byUser ? again : STAYS_OPEN].filter(Boolean).join(" ");
      const notice: SaveNotice = { kind: "failed", text };
      // Clicking on without a pause must not start the time over, or an impatient user never gets out.
      const at = !waited && before && before.to === asked.to && before.notice.text === text ? before.at : Date.now();
      stopped.current = asked.byUser ? { to: asked.to, opening, at, notice, drafts: draftSnapshot(), lost, results, resultsNow: () => asked.results?.() ?? [] } : null;
      latest.current.setNotice(notice, asked.after?.about);
      if (!asked.after) endWhenSettled(asked.kind, notice, lost, results, asked.results);
    }
    stay(asked);
  }

  /**
   * Takes `notice` away once nothing in `lost` is on screen any more and all of `results` are saved: an answer that
   * came after the time was up, the user's own Apply or Cancel, or Save results again made it untrue. So did a
   * draft that only quitting loses by now, unless `kind` is quitting.
   */
  function endWhenSettled(kind: LeaveKind, notice: SaveNotice, lost: DraftSave[], results: readonly string[], resultsNow?: () => readonly string[]): void {
    if (lost.length === 0 && results.length === 0) return; // it is about an edit on its way
    const check = () => {
      const shown = latest.current.shownNotice() === notice;
      const left = lostBy({ kind });
      if (shown && (lost.some((draft) => left.includes(draft)) || resultsNow?.().some((id) => results.includes(id)))) return;
      end();
      if (endIfSettled.current === check) endIfSettled.current = null;
      if (shown) latest.current.setNotice(null);
    };
    const end = onDraftsSettled(check);
    endIfSettled.current = check;
  }

  function leave(request: LeaveRequest): Promise<void> {
    return new Promise((resolve, reject) => begin({ ...request, agreed: null, end: { resolve, reject } }));
  }

  function begin(asked: Asked): void {
    // The usual move to another gap or page: at once, also while a workspace switch waits for its text.
    if (asked.kind === "view" && lostBy(asked).length === 0) return go(asked);
    const opening = latest.current.shownOpening();
    const current = wait.current;
    // A wait for a project no longer shown is over for the user: it must not hold up what the new one needs.
    if (current && current.opening === opening) {
      if (!asked.byUser) return stay(asked);
      console.info(`leave: ${asked.kind} replaces ${current.asked.kind}, still saving what is typed`);
      // While it waits no reason is on screen, so this gives up nothing new; what was given up for the same place stays so.
      const agreed = current.asked.to === asked.to ? current.asked.agreed : null;
      stay(current.asked);
      current.asked = { ...asked, agreed };
      return;
    }
    const before = standingStop(opening);
    if (asked.byUser && before?.to === asked.to && Date.now() - before.at >= AGAIN_AFTER_MS && !byHeldKey()) asked.agreed = before;
    const lost = lostBy(asked);
    const typed = typedOnes(lost).length > 0 || (!keepsProject(asked.kind) && hasQueuedEdits());
    if (coversAll(asked.givenUp ?? null, resultsLostBy(asked)) || (!typed && lost.length === 0 && resultsLostBy(asked).length === 0)) return go(asked);
    if (typed) {
      void settleThen(asked, opening, before);
      return;
    }
    // Nothing to save: the answer is known at once.
    const reason = reasonToStay(asked, null);
    if (reason !== null && !asked.agreed) return stop(asked, opening, reason, before, false);
    if (reason !== null) console.info(`leave: ${asked.kind} goes on without what is not applied or saved, asked again`);
    go(asked);
  }

  /** Saves what is typed, then carries out the last request made meanwhile, or stops it. */
  async function settleThen(first: Asked, opening: string, before: Stop | null): Promise<void> {
    const { settle, setNotice, onStale } = latest.current;
    console.info(`leave: ${first.kind} waits until what is typed is saved`);
    const own = { opening, asked: first };
    wait.current = own;
    stopped.current = null;
    const slow = setTimeout(() => setNotice({ kind: "info", text: "Saving…" }, first.after?.about), SAVING_SHOWN_AFTER_MS);
    let outcome: SaveOutcome;
    try {
      outcome = await settle(opening, first.agreed ? AGAIN_TIMEOUT_MS : LEAVE_TIMEOUT_MS);
    } catch (reason) {
      outcome = { kind: "failed", error: reason instanceof Error ? reason : new Error(String(reason)) };
    } finally {
      clearTimeout(slow);
    }
    const { asked } = own;
    if (wait.current === own) wait.current = null;
    if (outcome.kind === "switched") {
      console.info(`leave: ${asked.kind} dropped: another project was opened meanwhile`);
      stay(asked);
      onStale(asked.kind);
      return;
    }
    const reason = reasonToStay(asked, outcome);
    // Typed on since the reason was shown: that was not given up.
    if (reason !== null && !coversAll(asked.agreed, resultsLostBy(asked))) return stop(asked, opening, reason, before, true);
    if (reason !== null) console.info(`leave: ${asked.kind} goes on without what is not saved, asked again`);
    setNotice(null);
    go(asked);
  }

  return {
    leave,
    waiting: () => wait.current !== null && wait.current.opening === latest.current.shownOpening(),
    stoppedBy: (to, opening, notice, results) => {
      stopped.current = { to, opening, at: Date.now(), notice, drafts: draftSnapshot(), lost: draftsToSave().filter((draft) => !draft.quitOnly), results: results(), resultsNow: results };
    },
    resultsChanged: () => endIfSettled.current?.(),
    clearWhenSettled: (notice) =>
      endWhenSettled("quit", notice, draftsToSave().filter((draft) => !draft.leaveOnly && !draft.quitOnly), []),
  };
}
