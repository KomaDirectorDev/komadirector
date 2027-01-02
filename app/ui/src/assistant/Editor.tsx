/**
 * The assistant's message editor: multi-line text (Enter sends, Shift+Enter is a new line), chips
 * for what the message refers to (@-mentions of cuts, gaps and timeline items; cuts dragged from the cut
 * strip; images, folders and zips from the paperclip or dropped on the dock), and Send, which becomes
 * Stop while the agent works.
 */
import { type DragEvent, type KeyboardEvent, useEffect, useEffectEvent, useRef, useState } from "react";
import { useProject } from "../core/queries.ts";
import { currentDropZone } from "../frame/dropZone.ts";
import { getShell } from "../shell/index.ts";
import {
  CUT_DRAG_TYPE,
  type Chip,
  addChips,
  chipIcon,
  chipKey,
  cutChip,
  mentionQuery,
  mentionables,
  pathChips,
  promptBody,
  removeQuery,
  suggestions,
} from "./editor.ts";
import { type AssistantMessage, useAssistantDraftStore } from "./draft.ts";
import { ATTACHABLE_EXTENSIONS } from "./model.ts";

/** Message payload passed from `Editor` to `onSend`. */
export type Message = AssistantMessage;

/** "Sending…" shows only for a send that takes longer than this, so a screen reader does not announce every one. */
const SENDING_SHOWN_AFTER_MS = 300;

/** Whether `sending` has been true for longer than `SENDING_SHOWN_AFTER_MS`. */
function useSlowSend(sending: boolean): boolean {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (!sending) return;
    const timer = setTimeout(() => setSlow(true), SENDING_SHOWN_AFTER_MS);
    return () => {
      clearTimeout(timer);
      setSlow(false); // the next send counts from its own start
    };
  }, [sending]);
  return sending && slow;
}

/** Multi-line assistant composer backed by the per-opening draft store, with `@`-mentions and attachment chips. */
export function Editor({ busy, sending = false, canSend, imagePrompts, onSend, onStop }: {
  busy: boolean;
  /** Whether a submitted message is currently waiting for the core's answer. */
  sending?: boolean;
  /** Whether a message can go out now (an agent is ready, or one can be started). */
  canSend: boolean;
  imagePrompts: boolean;
  /** Sends the message; resolves true once it went out and the box was cleared (the draft store does that). */
  onSend: (message: Message) => Promise<boolean>;
  onStop: () => void;
}) {
  const project = useProject().data?.project ?? null;
  // Draft text and attachments live in the per-opening store so closing/reopening the dock keeps them.
  const text = useAssistantDraftStore((s) => s.text);
  const chips = useAssistantDraftStore((s) => s.chips);
  // Closed until a new core has said which project is open: text written before could not be kept for the right one
  // when that core dies too. Later reads, slow or failed, change nothing here.
  const closed = useAssistantDraftStore((s) => s.folder === undefined);
  const setText = useAssistantDraftStore((s) => s.setText);
  const setChips = useAssistantDraftStore((s) => s.setChips);
  const sendingShown = useSlowSend(sending);
  const [caret, setCaret] = useState(0);
  const [picked, setPicked] = useState(0);
  const [dismissed, setDismissed] = useState<number | null>(null);
  const [target, setTarget] = useState(false);
  const area = useRef<HTMLTextAreaElement>(null);

  const query = mentionQuery(text, caret);
  const open = query !== null && project !== null && dismissed !== query.start;
  const options = open ? suggestions(mentionables(project), query.query, chips) : [];
  const active = Math.min(picked, Math.max(0, options.length - 1));

  // Files dropped on the dock become chips (the shell reports their paths; `markDropZone` in the dock).
  const onDrop = useEffectEvent((paths: string[]) => {
    if (!closed) setChips((current) => addChips(current, pathChips(paths)));
  });
  useEffect(() => getShell().listen("file.drop", ({ paths }) => currentDropZone() === "assistant" && onDrop(paths)), []);

  const attach = async () => {
    const epoch = useAssistantDraftStore.getState().epoch;
    const { paths } = await getShell().invoke("dialog.open", {
      kind: "file",
      multiple: true,
      title: "Attach images",
      filters: [{ name: "Images", extensions: [...ATTACHABLE_EXTENSIONS] }],
    });
    // Ignore files picked after a project switch so they never land in the next project's box.
    useAssistantDraftStore.getState().addChipsIfEpoch(epoch, pathChips(paths));
  };

  const pick = (chip: Chip) => {
    if (!query) return;
    const next = removeQuery(text, query.start, query.query);
    setText(next.text);
    setCaret(next.caret);
    setChips((current) => addChips(current, [chip]));
    setPicked(0);
    requestAnimationFrame(() => {
      area.current?.focus();
      area.current?.setSelectionRange(next.caret, next.caret);
    });
  };

  const send = async () => {
    const trimmed = text.trim();
    if (!trimmed || !canSend) return;
    if (await onSend(promptBody(trimmed, chips, imagePrompts))) setCaret(0);
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing) return;
    if (open && options.length > 0) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        setPicked((active + (e.key === "ArrowDown" ? 1 : options.length - 1)) % options.length);
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        e.preventDefault();
        pick(options[active]!);
        return;
      }
    }
    if (open && e.key === "Escape") {
      e.preventDefault();
      setDismissed(query.start);
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void send();
    }
  };

  // Cuts dragged from the cut strip (an id in the drag data, never image bytes).
  const isCutDrag = (e: DragEvent) => e.dataTransfer.types.includes(CUT_DRAG_TYPE);
  const onDragOver = (e: DragEvent) => {
    if (closed || !isCutDrag(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    setTarget(true);
  };
  const onCutDrop = (e: DragEvent) => {
    setTarget(false);
    if (!isCutDrag(e) || !project) return;
    e.preventDefault();
    const ids = e.dataTransfer.getData(CUT_DRAG_TYPE).split("\n").filter(Boolean);
    const added = ids.map((id) => cutChip(project, id)).filter((c): c is Chip => c !== null);
    setChips((current) => addChips(current, added));
  };

  return (
    <form
      className={`assistant-editor${target ? " target" : ""}`}
      data-testid="assistant-editor"
      onSubmit={(e) => {
        e.preventDefault();
        void send();
      }}
      onDragOver={onDragOver}
      onDragLeave={() => setTarget(false)}
      onDrop={onCutDrop}
    >
      {open && options.length > 0 ? (
        <ul className="mention-menu" role="listbox" aria-label="Mention" data-testid="mention-menu">
          {options.map((c, i) => (
            <li
              key={chipKey(c)}
              role="option"
              aria-selected={i === active}
              data-testid="mention-option"
              onMouseDown={(e) => {
                e.preventDefault();
                pick(c);
              }}
            >
              <span className="chip-icon">{chipIcon(c)}</span> {c.label}
              <span className="muted"> {c.kind}</span>
            </li>
          ))}
        </ul>
      ) : null}
      <div className="editor-box">
        {chips.length > 0 ? (
          <ul className="chips" data-testid="assistant-chips">
            {chips.map((c) => (
              <li key={chipKey(c)} className={`chip ${c.kind}`} data-testid="assistant-chip" data-kind={c.kind} title={"path" in c ? c.path : c.label}>
                <span className="chip-icon">{chipIcon(c)}</span>
                {c.label}
                <button type="button" aria-label={`Remove ${c.label}`} onClick={() => setChips((current) => current.filter((x) => chipKey(x) !== chipKey(c)))}>
                  ✕
                </button>
              </li>
            ))}
          </ul>
        ) : null}
        <textarea
          ref={area}
          data-testid="assistant-input"
          rows={3}
          value={text}
          disabled={closed}
          placeholder={closed ? "Opening the project…" : busy ? "The agent is working…" : "Message the agent — @ to mention a cut or gap (Enter to send, Shift+Enter for a new line)"}
          onChange={(e) => {
            setText(e.target.value);
            setCaret(e.target.selectionStart);
            setDismissed(null);
          }}
          onSelect={(e) => setCaret(e.currentTarget.selectionStart)}
          onKeyDown={onKey}
        />
      </div>
      <div className="editor-actions">
        <button
          type="button"
          data-testid="assistant-attach"
          aria-label="Attach images"
          title="Attach images, or drop images, a folder or a zip on the dock"
          disabled={closed}
          onClick={() => void attach()}
        >
          📎
        </button>
        <span className="spacer" />
        <span className="muted assistant-sending" role="status" aria-live="polite" data-testid="assistant-sending">
          {sendingShown ? "Sending…" : ""}
        </span>
        {busy ? (
          <button type="button" data-testid="assistant-cancel" onClick={onStop}>
            Stop
          </button>
        ) : (
          <button type="submit" className="primary" data-testid="assistant-send" disabled={!canSend || !text.trim()}>
            Send
          </button>
        )}
      </div>
    </form>
  );
}
