/**
 * Registers the assistant message box and any waiting first message with `useProjectDraft`, and flushes a
 * waiting first message once the started agent thread becomes ready — even if the assistant dock was closed
 * meanwhile. Mounted inside `AssistantDraftKeeper` so keystrokes and streamed agent updates never
 * re-render the rest of `Workbench`.
 */
import { createElement, useEffect, useEffectEvent, useRef } from "react";
import { useAssistant, useAssistantActions, useShownOpening } from "../core/queries.ts";
import { useProjectDraft } from "../state/projectDrafts.ts";
import {
  ASSISTANT_DRAFT_LABEL,
  ASSISTANT_SENDING_LABEL,
  ASSISTANT_WAITING_LABEL,
  type SetAsideDraft,
  type WaitingMessage,
  activeSendClientId,
  composerDraftContent,
  countsAsKept,
  flushWaiting,
  hasOpenSend,
  hasUnreceivedWaiting,
  hasUnsentComposerDraft,
  keptDraftLabel,
  receivedSendQuitDraft,
  trackReceivedSend,
  useAssistantDraftStore,
  waitingDraftContent,
} from "./draft.ts";

/** Keeps the open project's assistant draft registered with `leave()` and sends a waiting first message once ready. */
export function useAssistantDraft(): void {
  const text = useAssistantDraftStore((s) => s.text);
  const chips = useAssistantDraftStore((s) => s.chips);
  const waiting = useAssistantDraftStore((s) => s.waiting);
  const asked = useAssistantDraftStore((s) => s.asked);
  const sending = useAssistantDraftStore((s) => s.sending);
  const status = useAssistant().data;
  const openId = activeSendClientId({ sending, waiting, asked });
  // Remember that this send's `clientId` was echoed until the send ends, so clearing `status.entries`
  // during New/Close/Open before `reset()` never re-registers the draft as typed during the switch.
  const seen = useRef<string | null>(null);
  const received = trackReceivedSend(seen, openId, status?.entries);
  const entries = received && openId !== null ? [{ kind: "user" as const, clientId: openId }] : status?.entries;
  const actions = useAssistantActions();
  const shownOpening = useShownOpening();
  const flushing = useRef<WaitingMessage | null>(null);

  // Registered separately so if the user edits the box while a first message waits, `leave()` names both.
  // Once the core's live transcript echoes this send's `clientId`, switch notices omit it.
  useProjectDraft(hasUnreceivedWaiting({ waiting, asked }, entries), {
    label: ASSISTANT_WAITING_LABEL,
    content: waitingDraftContent(waiting),
    projectOnly: true,
    leaveOnly: true,
  });
  // A message on its way that the box no longer holds would be lost if the core refuses it after leaving.
  useProjectDraft(hasOpenSend({ text, chips, sending }, entries), {
    label: ASSISTANT_SENDING_LABEL,
    content: sending ? composerDraftContent({ text: sending.sent.text, chips: [...sending.sent.chips] }) : [],
    projectOnly: true,
    leaveOnly: true,
  });
  useProjectDraft(hasUnsentComposerDraft({ text, chips, waiting, sending }, entries), {
    label: ASSISTANT_DRAFT_LABEL,
    content: composerDraftContent({ text, chips }),
    projectOnly: true,
    leaveOnly: true,
  });
  // Quitting still names an in-flight message even after its entry was echoed: only quitting can lose the
  // text if the running conversation save hangs or fails.
  const quitOnlyDraft = receivedSendQuitDraft({ text, chips, sending, waiting, asked }, received);
  useProjectDraft(quitOnlyDraft !== null, {
    label: quitOnlyDraft?.label ?? ASSISTANT_DRAFT_LABEL,
    content: quitOnlyDraft?.content ?? [],
    projectOnly: true,
    leaveOnly: true,
    quitOnly: true,
  });

  const flush = useEffectEvent(() =>
    flushWaiting(flushing, shownOpening, status, (current, threadInstance) =>
      actions.prompt.mutateAsync({ ...current.message, clientId: current.clientId, threadInstance, opening: current.opening })));

  useEffect(() => {
    flush();
  }, [waiting, waiting?.instance, shownOpening, status?.state, status?.threadInstance]);
}

/** Headless component mounted in `Workbench` so assistant draft and streaming updates never re-render the workbench. */
export function AssistantDraftKeeper() {
  useAssistantDraft();
  return createElement(KeptDrafts);
}

/** Registers every message kept in memory; in the workbench, and on the core screen while no core runs. */
export function KeptDrafts() {
  const asides = useAssistantDraftStore((s) => s.asides);
  return asides.map((kept) => createElement(KeptDraft, { key: kept.folder ?? "", kept }));
}

/**
 * Registers a message kept for a project that is not open: quitting loses it, a switch does not. Once that
 * project is open the message is in the box and counts there, not here.
 */
function KeptDraft({ kept }: { kept: SetAsideDraft }): null {
  useProjectDraft(countsAsKept(kept), {
    label: keptDraftLabel(kept),
    content: composerDraftContent(kept),
    projectOnly: true,
    leaveOnly: true,
    quitOnly: true,
  });
  return null;
}
