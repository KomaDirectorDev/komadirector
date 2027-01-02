/**
 * The assistant message box's in-memory draft and any first message waiting for the agent to start.
 * Kept per project opening outside `AssistantDock` so closing and reopening the dock (or reading a past
 * thread) keeps what the user typed and attached, and a waiting first message still goes out once the agent
 * is ready. Save as keeps the opening and therefore the draft; a new opening clears it so text never moves
 * into another project. A message that could not be sent comes back into the box, in front of what the user
 * wrote meanwhile. When the core dies or restarts, the draft is set aside in memory until the same project
 * is open again (`setAside`, `showProject`), one per project; quitting names it, because it is lost then. Nothing can
 * be written before a new core has said which project is open (`folder`). Never written to disk or logged.
 */
import { CoreError } from "@komadirector/core-client";
import { create } from "zustand";
import { type Chip, type Mention, addChips, chipKey } from "./editor.ts";
import type { AssistantEntry } from "./model.ts";

/** A message payload sent to the core once an agent is ready. */
export interface AssistantMessage {
  text: string;
  images: string[];
  mentions: Mention[];
}

/**
 * The composer's text and attachments when a send was triggered, so only what was sent is cleared, and all of it
 * can come back when it could not be sent.
 */
export interface ComposerSnapshot {
  text: string;
  chips: readonly Chip[];
}

/** A message whose request to a ready agent is not answered yet. */
export interface SendingMessage {
  /** Client-made label echoed on the core's user entry for this send. */
  clientId: string;
  /** Composer contents at the moment the message was submitted. */
  sent: ComposerSnapshot;
}

/** A first message sent while no agent ran, bound to the opening and thread instance its start began. */
export interface WaitingMessage {
  /** Client-made label echoed on the core's user entry once this message is sent. */
  clientId: string;
  opening: string;
  message: AssistantMessage;
  /** Unknown until `POST /assistant/start` answers with the new thread's instance. */
  instance: number | null;
  /** Composer contents at the moment the waiting message was submitted, so newer edits are never cleared. */
  sent: ComposerSnapshot;
}

/** Generates a plain client-made id for one prompt send (`POST /assistant/prompt` `clientId`). */
export function newClientMessageId(): string {
  return crypto.randomUUID();
}

/** What the waiting-message effect should do for the current assistant status. */
export type WaitingAction = "wait" | "send" | "drop-other-thread" | "drop-ended";

/** Draft label shown by `leave()` when the assistant box holds unsent text or attachments. */
export const ASSISTANT_DRAFT_LABEL = "the assistant message (Send)";

/** Draft label shown by `leave()` when a first message is waiting for the agent to start. */
export const ASSISTANT_WAITING_LABEL = "an assistant message waiting for the agent";

/** Draft label shown by `leave()` when a message is on its way and the box no longer holds it. */
export const ASSISTANT_SENDING_LABEL = "an assistant message still being sent";

/** The draft itself: what is set aside while the core is gone. */
type Draft = Pick<AssistantDraftState, "text" | "chips" | "waiting" | "asked" | "sending" | "failure">;

/** The draft of a project whose core went away, kept in memory until that project is open again. */
export interface SetAsideDraft extends Draft {
  /** The project's folder; null when none was open. */
  folder: string | null;
  /** What the top bar called the project, for the question on quitting; null when none was open. */
  name: string | null;
}

/** In-memory assistant composer draft state for the current project opening. */
export interface AssistantDraftState {
  /** Monotonic counter incremented on every `reset()` and `setAside()`, so a late send or file pick never touches a new project's box. */
  epoch: number;
  text: string;
  chips: Chip[];
  waiting: WaitingMessage | null;
  /** `waiting` once its request to the agent went out, so a lost core leaves its outcome unknown. */
  asked: WaitingMessage | null;
  /** The message on its way to a ready agent. Only one goes out at a time, so a second Enter never sends it twice. */
  sending: SendingMessage | null;
  /** Why the last start or send failed, for the dock to show; null after the next try, a success or a project switch. */
  failure: string | null;
  /**
   * The folder of the project on screen (null: none open); undefined until a new core has said which one is open.
   * Until then the message box is closed: nobody could tell which project its text is for.
   */
  folder: string | null | undefined;
  /** What the top bar calls that project; null when none is open or it is not known yet. */
  name: string | null;
  /** The drafts of projects whose core went away, one per project; another project never gets one. */
  asides: readonly SetAsideDraft[];
  setText(text: string): void;
  setChips(next: Chip[] | ((current: Chip[]) => Chip[])): void;
  /** Appends chips from an async picker only if the opening `epoch` has not changed. */
  addChipsIfEpoch(epoch: number, added: readonly Chip[]): void;
  /** Sets the first message that waits for the agent; a new one is a new try, so the last failure is cleared. */
  setWaiting(waiting: WaitingMessage | null): void;
  /** Marks `target` as on its way to the agent and clears the last failure. */
  startSending(target: SendingMessage): void;
  /**
   * Ends `target`, if it is still the message on its way. Without a `failure` it went out: the box is cleared
   * when it still holds just that message. Else the message comes back into the box and `failure` is shown.
   * Returns whether the box was cleared. After a project switch `target` is gone and nothing happens.
   */
  finishSending(target: SendingMessage, failure: string | null): boolean;
  /** Sets or clears the failure the dock shows. */
  setFailure(failure: string | null): void;
  /** Records the started thread instance on `target`, if `target` is still the active waiting message. */
  bindWaitingInstance(target: WaitingMessage, instance: number): void;
  /** Notes that the request of `target` went out. */
  askWaiting(target: WaitingMessage): void;
  /** Drops `target` without bringing its text back, for a message of another project; else use `returnWaiting`. */
  clearWaiting(target: WaitingMessage): void;
  /** `target` went out: it no longer waits, and the box is cleared when it still holds just that message. */
  finishWaiting(target: WaitingMessage): void;
  /**
   * `target` was not sent: if it still waits, it comes back into the box (`returnToComposer`) and `failure`, when
   * there is one, is shown. After a project switch `target` no longer waits and nothing happens.
   */
  returnWaiting(target: WaitingMessage, failure: string | null): void;
  /** Clears text, attachments and any waiting message for a new project opening. */
  reset(): void;
  /**
   * The core went away and the workbench with it: keeps the draft aside for the project it was written in and
   * empties the box. Drafts set aside earlier for other projects stay.
   */
  setAside(): void;
  /**
   * The project `name` in `folder` is on screen (null: none is open; Save as changes it within an opening). A draft set
   * aside for it comes back into the box. A message that was still open comes back with the reason, as after a
   * lost connection, and is never sent again by itself. The box opens with this same change, so it is never seen
   * open and still empty.
   */
  showProject(folder: string | null, name?: string | null): void;
}

/** Captures the composer's current text and chip keys so a send only clears what was actually sent. */
export function composerSnapshot(text: string, chips: readonly Chip[]): ComposerSnapshot {
  return { text, chips: [...chips] };
}

/** Whether the composer still holds the exact text and chips captured in `snapshot`. */
export function matchesComposer(state: Pick<AssistantDraftState, "text" | "chips">, snapshot: ComposerSnapshot): boolean {
  if (state.text !== snapshot.text || state.chips.length !== snapshot.chips.length) return false;
  return state.chips.every((chip, i) => chipKey(chip) === chipKey(snapshot.chips[i]!));
}

/**
 * Whether `text` still starts with the message `sent`, followed by its end or white space. Anything else does not
 * count, also not a match further on or "gap 12" for "gap 1": showing a message twice is better than losing it.
 */
function holdsMessage(text: string, sent: string): boolean {
  const message = sent.trim();
  const box = text.trimStart();
  return box.startsWith(message) && /^(?:\s|$)/.test(box.slice(message.length));
}

/**
 * The box after a message that was not sent came back: its text in front of what the user wrote meanwhile,
 * with a line break between, and its attachments in front of the others. A box that still starts with the message
 * keeps its text, so an unchanged box stays as it is. No attachment is dropped, not even above the limits of one
 * message: the core says so when it is sent.
 */
export function returnToComposer(box: Pick<AssistantDraftState, "text" | "chips">, sent: ComposerSnapshot): { text: string; chips: Chip[] } {
  if (matchesComposer(box, sent)) return { text: box.text, chips: box.chips };
  const back = new Set(sent.chips.map(chipKey));
  const chips = [...sent.chips, ...box.chips.filter((chip) => !back.has(chipKey(chip)))];
  if (holdsMessage(box.text, sent.text)) return { text: box.text, chips };
  return { text: box.text.trim() ? `${sent.text}\n${box.text}` : sent.text, chips };
}

/**
 * What the dock says about a failed start or send: the core's own words. When the connection was lost, nobody
 * knows whether the core took the request. A message is then not sent again by itself, and the user is told to look.
 */
export function failureText(step: "start" | "send", error: unknown): string {
  if (error instanceof CoreError && error.status === 0) {
    return step === "start"
      ? "The connection was lost while the agent was starting. Your message was not sent."
      : "The connection was lost while your message was being sent. It may have reached the agent: check the conversation before you send it again.";
  }
  const message = error instanceof Error ? error.message : "";
  return message || (step === "start" ? "The agent could not be started. Your message was not sent." : "Your message was not sent.");
}

/** The `clientId` of the prompt request currently in flight, if any (`sending`, or `waiting` once sent). */
export function activeSendClientId(
  state: Pick<AssistantDraftState, "sending" | "waiting" | "asked">,
): string | null {
  return state.sending?.clientId ?? (state.asked !== null && state.asked === state.waiting ? state.waiting.clientId : null);
}

/**
 * Updates `seen` (the `clientId` already echoed by the core for the current in-flight send) and returns
 * whether `openId` is known as accepted by the core. Once seen, it stays remembered until that send
 * ends (even if the entry list is cleared during a project switch), and is cleared as soon as no send is
 * open or a different send starts so a failed send is named again and memory never reaches the next message.
 */
export function trackReceivedSend(
  seen: { current: string | null },
  openId: string | null,
  entries: readonly Pick<AssistantEntry, "kind" | "clientId">[] | undefined,
): boolean {
  if (openId === null) {
    seen.current = null;
    return false;
  }
  if (seen.current !== openId) {
    seen.current = isMessageReceived(openId, entries) ? openId : null;
  }
  return seen.current === openId;
}

/**
 * Whether the live conversation already shows the user entry that the core echoed for `clientId`.
 * Matched strictly by the core-echoed `clientId` (never by text or time): when in doubt, returns `false`.
 */
export function isMessageReceived(
  clientId: string | null | undefined,
  entries: readonly Pick<AssistantEntry, "kind" | "clientId">[] | undefined,
): boolean {
  if (!clientId || !entries) return false;
  return entries.some((entry) => entry.kind === "user" && entry.clientId === clientId);
}

/**
 * Whether a first message is waiting for the agent and not yet shown as received in the conversation.
 */
export function hasUnreceivedWaiting(
  state: Pick<AssistantDraftState, "waiting" | "asked">,
  entries?: readonly Pick<AssistantEntry, "kind" | "clientId">[],
): boolean {
  if (state.waiting === null) return false;
  return !(state.asked === state.waiting && isMessageReceived(state.waiting.clientId, entries));
}

/**
 * Whether the composer holds unsent text or attachments distinct from any waiting first message or
 * in-flight send already shown as received in the conversation.
 * Empty or whitespace-only text with no attachments is not a draft.
 */
export function hasUnsentComposerDraft(
  state: Pick<AssistantDraftState, "text" | "chips" | "waiting"> & { sending?: SendingMessage | null },
  entries?: readonly Pick<AssistantEntry, "kind" | "clientId">[],
): boolean {
  const hasBox = state.text.trim().length > 0 || state.chips.length > 0;
  if (!hasBox) return false;
  if (state.waiting !== null && matchesComposer(state, state.waiting.sent)) return false;
  if (
    state.sending != null &&
    matchesComposer(state, state.sending.sent) &&
    isMessageReceived(state.sending.clientId, entries)
  ) {
    return false;
  }
  return true;
}

/** Whether the assistant box holds unsent text, attachments, or a first message waiting for the agent. */
export function hasAssistantDraft(state: Pick<AssistantDraftState, "text" | "chips" | "waiting">): boolean {
  return state.waiting !== null || hasUnsentComposerDraft(state);
}

/**
 * Whether a message is on its way that the box no longer holds (emptied or changed) and that is not yet shown as
 * received in the conversation: leaving would lose it if the core refuses it. While the box still
 * holds it, the box itself counts.
 */
export function hasOpenSend(
  state: Pick<AssistantDraftState, "text" | "chips" | "sending">,
  entries?: readonly Pick<AssistantEntry, "kind" | "clientId">[],
): boolean {
  return (
    state.sending !== null &&
    !isMessageReceived(state.sending.clientId, entries) &&
    !matchesComposer(state, state.sending.sent)
  );
}

/** How one part of the assistant's draft is registered with `useProjectDraft`. */
export interface AssistantDraftPart {
  /** Whether leaving or quitting would lose it. */
  dirty: boolean;
  label: string;
  /** Stays the same when the core shows the message as received, so what the user was told still counts. */
  content: readonly unknown[];
  /** The conversation shows the message, so only quitting can lose it: when the save under way hangs or fails. */
  quitOnly: boolean;
}

/**
 * What the assistant's draft would lose: a first message that waits for the agent, a message on its way that the box no
 * longer holds, and the box itself. Each stays one draft from the moment it is sent until the core's answer. Once
 * the conversation shows it, only its `quitOnly` changes, so a notice on quitting stays and quitting again goes on.
 *
 * `entries` is the live conversation. `seen` remembers which send it showed (`trackReceivedSend`) and is kept between
 * calls: the list is emptied during a project switch, and the message must not count as typed then.
 */
export function assistantDraftParts(
  seen: { current: string | null },
  state: Pick<AssistantDraftState, "text" | "chips" | "waiting" | "asked" | "sending">,
  entries: readonly Pick<AssistantEntry, "kind" | "clientId">[] | undefined,
): { waiting: AssistantDraftPart; sending: AssistantDraftPart; box: AssistantDraftPart } {
  const { waiting, sending } = state;
  const openId = activeSendClientId(state);
  const received = trackReceivedSend(seen, openId, entries);
  const known = received && openId !== null ? [{ kind: "user" as const, clientId: openId }] : entries;
  const unsentBox = hasUnsentComposerDraft(state, known);
  const sentBox = received && sending !== null && matchesComposer(state, sending.sent);
  return {
    waiting: {
      dirty: waiting !== null,
      label: ASSISTANT_WAITING_LABEL,
      content: waitingDraftContent(waiting),
      quitOnly: !hasUnreceivedWaiting(state, known),
    },
    sending: {
      dirty: sending !== null && !matchesComposer(state, sending.sent),
      label: ASSISTANT_SENDING_LABEL,
      content: sending ? composerDraftContent({ text: sending.sent.text, chips: [...sending.sent.chips] }) : [],
      quitOnly: !hasOpenSend(state, known),
    },
    box: {
      dirty: unsentBox || sentBox,
      label: ASSISTANT_DRAFT_LABEL,
      content: composerDraftContent(state),
      quitOnly: !unsentBox,
    },
  };
}

/** Whether quitting would lose a message kept in `kept`; a notice alone is no loss. */
export function countsAsKept(kept: SetAsideDraft): boolean {
  return kept.sending !== null || hasAssistantDraft(kept);
}

/** The longest label `window.closeAnswer` takes in `unapplied`; the shell gets no answer at all with a longer one. */
const LABEL_MAX = 200;

/**
 * Draft label shown on quitting for a message kept for a project that is not open: its name, never its path. A long
 * name is cut so that the label fits.
 */
export function keptDraftLabel(kept: Pick<SetAsideDraft, "name" | "folder">): string {
  if (kept.folder === null) return "the assistant message kept from when no project was open";
  const label = (name: string) => `the assistant message kept for the project "${name}"`;
  return label((kept.name ?? "Untitled").slice(0, LABEL_MAX - label("").length).replace(/[\uD800-\uDBFF]$/, ""));
}

/** Snapshot content for the unsent-composer draft, changing whenever text or attachments change. */
export function composerDraftContent(state: Pick<AssistantDraftState, "text" | "chips">): readonly unknown[] {
  return [state.text, state.chips.map(chipKey).join("\0")];
}

/** Snapshot content for a waiting first message, changing whenever a different message waits. */
export function waitingDraftContent(waiting: WaitingMessage | null): readonly unknown[] {
  if (!waiting) return [];
  return [waiting.opening, waiting.sent.text, waiting.sent.chips.map(chipKey).join("\0")];
}

/**
 * Decides what to do with a first message waiting for the agent to start:
 * - waits while `start` has not answered yet (`instance === null`) or while `status` is on an older instance;
 * - sends once the started thread instance reaches `ready`;
 * - drops (the message comes back into the box, unless the opening changed) if another thread became ready, the opening changed, or the started thread ended.
 */
export function shouldFlushWaiting(
  waiting: WaitingMessage | null,
  opening: string,
  state: string | undefined,
  threadInstance: number | undefined,
): WaitingAction {
  if (!waiting) return "wait";
  if (waiting.opening !== opening) return "drop-other-thread";
  if (waiting.instance === null) return "wait";
  if (state === "ready") return threadInstance === waiting.instance ? "send" : "drop-other-thread";
  if ((state === "error" || state === "stopped") && (threadInstance === undefined || threadInstance >= waiting.instance)) {
    return "drop-ended";
  }
  return "wait";
}

const EMPTY: Draft = { text: "", chips: [], waiting: null, asked: null, sending: null, failure: null };

/** The draft with a message still open brought back into the box: the core that could have answered is gone. */
function closeOpenMessage(draft: Draft): Pick<Draft, "text" | "chips" | "failure"> {
  const open = draft.sending ?? draft.waiting;
  if (open === null) return { text: draft.text, chips: draft.chips, failure: draft.failure };
  const step = draft.sending !== null || draft.asked === draft.waiting ? "send" : "start";
  return { ...returnToComposer(draft, open.sent), failure: failureText(step, new CoreError("NetworkError", "", 0)) };
}

/** Changes the draft `has` finds: the one on screen, else one set aside, whose answer can still come. */
function changeDraft(
  s: AssistantDraftState,
  has: (draft: Draft) => boolean,
  next: (draft: Draft) => Partial<Draft>,
): Partial<AssistantDraftState> {
  if (has(s)) return next(s);
  if (!s.asides.some(has)) return s;
  return { asides: s.asides.map((kept) => (has(kept) ? { ...kept, ...next(kept) } : kept)) };
}

/** Zustand store holding the open project's in-memory assistant draft and waiting first message. */
export const useAssistantDraftStore = create<AssistantDraftState>((set) => ({
  epoch: 0,
  ...EMPTY,
  folder: undefined,
  name: null,
  asides: [],
  setText: (text) => set({ text }),
  setChips: (next) => set((s) => ({ chips: typeof next === "function" ? next(s.chips) : next })),
  addChipsIfEpoch: (epoch, added) =>
    set((s) => (s.epoch === epoch && added.length > 0 ? { chips: addChips(s.chips, added) } : s)),
  setWaiting: (waiting) => set({ waiting, failure: null }),
  startSending: (sending) => set({ sending, failure: null }),
  finishSending: (target, failure) => {
    let cleared = false;
    set((s) => changeDraft(s, (draft) => draft.sending === target, (draft) => {
      if (failure !== null) return { sending: null, failure, ...returnToComposer(draft, target.sent) };
      cleared = matchesComposer(draft, target.sent);
      return { sending: null, ...(cleared ? { text: "", chips: [] } : {}) };
    }));
    return cleared;
  },
  setFailure: (failure) => set({ failure }),
  bindWaitingInstance: (target, instance) =>
    set((s) => (s.waiting === target ? { waiting: { ...target, instance } } : s)),
  askWaiting: (target) => set((s) => (s.waiting === target ? { asked: target } : s)),
  clearWaiting: (target) => set((s) => (s.waiting === target ? { waiting: null } : s)),
  finishWaiting: (target) =>
    set((s) => changeDraft(s, (draft) => draft.waiting === target, (draft) =>
      ({ waiting: null, asked: null, ...(matchesComposer(draft, target.sent) ? { text: "", chips: [] } : {}) }))),
  returnWaiting: (target, failure) =>
    set((s) => changeDraft(s, (draft) => draft.waiting === target, (draft) =>
      ({ waiting: null, asked: null, failure, ...returnToComposer(draft, target.sent) }))),
  reset: () =>
    set((s) => {
      if (s.waiting !== null) {
        console.info("assistant: the project changed; a message waiting for the agent was not sent");
      }
      return { epoch: s.epoch + 1, ...EMPTY };
    }),
  setAside: () =>
    set((s) => {
      const { folder, name, text, chips, waiting, asked, sending, failure } = s;
      const left = { epoch: s.epoch + 1, ...EMPTY, folder: undefined, name: null };
      const empty = !text.trim() && chips.length === 0 && waiting === null && sending === null;
      // Before the project is known the box is closed, so there is nothing to keep. A notice alone is kept too.
      if (folder === undefined || (empty && failure === null)) return left;
      console.info("assistant: the core went away; the unsent message is kept for the same project");
      return { ...left, asides: [...s.asides, { folder, name, text, chips, waiting, asked, sending, failure }] };
    }),
  showProject: (folder, name = null) =>
    set((s) => {
      const kept = s.asides.find((draft) => draft.folder === folder);
      if (kept === undefined) return { folder, name };
      const back = closeOpenMessage(kept);
      console.info("assistant: the same project is open again; the unsent message is back in the box");
      const asides = s.asides.filter((draft) => draft !== kept);
      return { folder, name, asides, failure: back.failure, ...returnToComposer(s, back) };
    }),
}));

/** The part of the assistant's status that decides about a waiting first message. */
export interface WaitingStatus {
  state: string;
  threadInstance: number;
}

/**
 * Does what `shouldFlushWaiting` decides for the message in the store: sends it with `send`, brings it back into
 * the box or drops it. `flushing` holds the message whose request is open, and is kept between calls.
 */
export function flushWaiting(
  flushing: { current: WaitingMessage | null },
  opening: string,
  status: WaitingStatus | undefined,
  send: (message: WaitingMessage, threadInstance: number) => Promise<unknown>,
): void {
  const current = useAssistantDraftStore.getState().waiting;
  // Its request is on the way: only the answer says whether it went out. A status that comes first (the agent took
  // it and ended at once) must not bring it back into the box.
  if (current !== null && flushing.current === current) return;
  const action = shouldFlushWaiting(current, opening, status?.state, status?.threadInstance);
  if (action === "wait" || !current) return;
  if (current.opening !== opening) {
    console.info("assistant: a message waiting for the agent belongs to another opening; dropped");
    useAssistantDraftStore.getState().clearWaiting(current);
    return;
  }
  if (action !== "send" || current.instance === null) {
    // Why an agent ended is the status's message, which the dock shows already.
    console.info(`assistant: the waiting message was not sent and is back in the box (${action})`);
    useAssistantDraftStore.getState().returnWaiting(current, null);
    return;
  }
  flushing.current = current;
  useAssistantDraftStore.getState().askWaiting(current);
  void send(current, current.instance)
    .then(
      () => useAssistantDraftStore.getState().finishWaiting(current),
      (error: unknown) => {
        console.warn("assistant: sending the waiting message failed");
        useAssistantDraftStore.getState().returnWaiting(current, failureText("send", error));
      },
    )
    .finally(() => {
      if (flushing.current === current) flushing.current = null;
    });
}
