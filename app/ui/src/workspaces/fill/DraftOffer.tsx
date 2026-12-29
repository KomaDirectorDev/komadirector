import { type KeyboardEvent, type MouseEvent, useId, useLayoutEffect, useRef } from "react";
import { type DismissedText, type FieldOffer, type FieldOffers, type OfferRow, type PromptField, linesNow, offerRows, offersDraft } from "./draftedTexts.ts";

/**
 * The texts offered beside a prompt field: a draft that did not go in, because the text changed since the draft
 * was asked for, and each text that was replaced. The words fit a text of a plugin, the assistant or another client alike. They look like suggested steps (`IntentCard`). A text that
 * the field holds is not shown. A replaced text that was dismissed leaves a line with **Undo** in its place.
 */
export function DraftOffer({ field, offers, dismissed, shown, onUse, onDismiss, onUndo, onFocusField }: {
  field: PromptField;
  offers: FieldOffers | undefined;
  /** The replaced texts of this field that Undo brings back, newest first. */
  dismissed: readonly DismissedText[];
  /** The text in the field. */
  shown: string;
  onUse: (line: FieldOffer) => void;
  onDismiss: (line: FieldOffer) => void;
  onUndo: (dismissed: DismissedText) => void;
  /** Moves focus back to the prompt field after the last visible line is dismissed. */
  onFocusField?: () => void;
}) {
  // Several lines have buttons of the same name: the text of its line describes each one.
  const id = useId();
  const firstButtons = useRef<(HTMLButtonElement | null)[]>([]);
  const drawn = useRef<readonly OfferRow[]>([]);
  const rows = offerRows(offers ? linesNow(offers, shown) : [], dismissed).filter(({ line }) => line.text.value !== shown);

  // The focus follows an Undo that a line above it moved: its button must not turn into another one under a key press.
  useLayoutEffect(() => {
    const undo = drawn.current[firstButtons.current.findIndex((button) => button !== null && button === document.activeElement)]?.undo;
    drawn.current = rows;
    const place = undo ? rows.findIndex((row) => row.undo === undo) : -1;
    if (place >= 0) firstButtons.current[place]?.focus({ preventScroll: true });
  });

  if (rows.length === 0) return null;
  const target = field === "text" ? "the prompt" : "the negative prompt";
  /** A held Enter or Space does not keep pressing, nor carry over if a line changes. */
  const ignoreRepeat = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
  };
  /** The second click of a double click does nothing: another button can stand there by then. */
  const isSecondClick = (event: MouseEvent) => event.detail > 1;

  // Rows and their buttons are keyed by place, so the focus stays on a button whose line changes.
  return rows.map(({ line, undo }, place) => {
    const isDraft = offersDraft(line);
    const textId = `${id}-${place}`;
    const handleDismiss = (event: MouseEvent) => {
      if (isSecondClick(event)) return;
      onDismiss(line);
      if (!isDraft) {
        // Undo takes this place.
        firstButtons.current[place]?.focus();
      } else if (rows.length === 1) onFocusField?.();
      else firstButtons.current[Math.min(place, rows.length - 2)]?.focus();
    };
    const handleFirst = (event: MouseEvent) => {
      if (isSecondClick(event)) return;
      if (!undo) {
        onUse(line);
        return;
      }
      onUndo(undo);
      firstButtons.current[place]?.focus();
    };
    const [label, name] = undo
      ? ["Undo", `Undo: offer the text for ${target} again`]
      : isDraft ? ["Use this text", `Use this text as ${target}`] : ["Put back", `Put back as ${target}`];
    return (
      <div key={place} className="intent-step suggestion" data-testid={undo ? `dismissed-${field}` : `drafted-${field}`}>
        <p className="muted meta-line" role="status">
          {undo ? "Dismissed." : isDraft ? "Another text for this field:" : "The text that was replaced:"}
        </p>
        {/* Beside Undo the text is hidden but keeps its room, and nothing stands where Dismiss was: a second press at
            the same place hits no button, and no line below moves. */}
        <p id={textId} className="meta-line" style={undo ? { visibility: "hidden" } : undefined}>{line.text.value}</p>
        <div className="row">
          <button
            ref={(el) => { firstButtons.current[place] = el; }}
            type="button"
            className="mini"
            aria-label={name}
            aria-describedby={textId}
            onKeyDown={ignoreRepeat}
            onClick={handleFirst}
          >
            {label}
          </button>
          {undo ? null : (
            <button
              type="button"
              className="mini"
              aria-label={`Dismiss the text offered for ${target}`}
              aria-describedby={textId}
              onKeyDown={ignoreRepeat}
              onClick={handleDismiss}
            >
              Dismiss
            </button>
          )}
        </div>
      </div>
    );
  });
}
