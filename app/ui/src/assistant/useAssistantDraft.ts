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
  type AssistantDraftPart,
  type SetAsideDraft,
  type WaitingMessage,
  assistantDraftParts,
  composerDraftContent,
  countsAsKept,
  flushWaiting,
  keptDraftLabel,
  useAssistantDraftStore,
} from "./draft.ts";

/** Keeps the open project's assistant draft registered with `leave()` and sends a waiting first message once ready. */
export function useAssistantDraft(): void {
  const text = useAssistantDraftStore((s) => s.text);
  const chips = useAssistantDraftStore((s) => s.chips);
  const waiting = useAssistantDraftStore((s) => s.waiting);
  const asked = useAssistantDraftStore((s) => s.asked);
  const sending = useAssistantDraftStore((s) => s.sending);
  const status = useAssistant().data;
  // Which send the conversation showed, kept until that send ends (`assistantDraftParts`).
  const seen = useRef<string | null>(null);
  const parts = assistantDraftParts(seen, { text, chips, waiting, asked, sending }, status?.entries);
  const actions = useAssistantActions();
  const shownOpening = useShownOpening();
  const flushing = useRef<WaitingMessage | null>(null);

  // Registered apart, so if the user edits the box while a message waits or is on its way, `leave()` names both.
  useDraftPart(parts.waiting);
  useDraftPart(parts.sending);
  useDraftPart(parts.box);

  const flush = useEffectEvent(() =>
    flushWaiting(flushing, shownOpening, status, (current, threadInstance) =>
      actions.prompt.mutateAsync({ ...current.message, clientId: current.clientId, threadInstance, opening: current.opening })));

  useEffect(() => {
    flush();
  }, [waiting, waiting?.instance, shownOpening, status?.state, status?.threadInstance]);
}

/** Registers one part of the draft: it is no project content, and lives beside the workspaces. */
function useDraftPart({ dirty, ...save }: AssistantDraftPart): void {
  useProjectDraft(dirty, { ...save, projectOnly: true, leaveOnly: true });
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
