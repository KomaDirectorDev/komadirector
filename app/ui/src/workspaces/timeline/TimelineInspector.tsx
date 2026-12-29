import { type FormEvent, type MouseEvent, type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import type { Scoped } from "../../core/projectScope.ts";
import { type FieldDraft, draftSaved, isUnsaved, typedValue } from "../../state/fieldDraft.ts";
import { useProjectDraft } from "../../state/projectDrafts.ts";
import { StageImage } from "../fill/StageImage.tsx";
import {
  FITS,
  MOTIONS,
  RETIMES,
  TRANSITIONS,
  type TimelineEdit,
  type TimelineField,
  type TimelineItem,
  focusAt,
  isClipItem,
  itemImage,
  optionsWith,
  parseFrames,
  presetLabel,
  secondsToFrames,
} from "./model.ts";

const FOCUS_WIDTH = 240;

/** What the inspector shows and how it saves: one timeline item of the project version `version`. */
export interface TimelineInspectorProps {
  item: TimelineItem;
  label: string;
  fps: number;
  cuts: readonly { id: string; derived?: string | null }[];
  /** The gap whose transition plays into this item, with its cut labels: edits to the transition go to it. */
  /** Set only while that gap holds a transition (`Gap.transition`); a plain `cut` there clears it in the core. */
  transitionGap: { label: string } | null;
  /** The version of the project shown here: a saved length is shown from its draft until this one holds it. */
  version: Scoped;
  /** Saves one change; resolves to the project version that has it, or null when it was refused. Changes are applied in order. */
  onEdit: (edit: TimelineEdit) => Promise<Scoped | null>;
  /** For a clip item: what the gap's clip is, e.g. "8 frames · 8 fps · 64×40 · upscaled to 90×56". */
  clipInfo?: string | null;
  /** For an item inside a root gap: the gap hint and total gap length editor. */
  gapDuration?: {
    hint: string;
    lengthFrames: number;
    onSetLength: (durationFrames: number) => Promise<Scoped | null>;
  } | null;
}

/**
 * Duration, motion, focus and transition of the selected timeline item (FR-14). Every change is saved
 * at once; controls stay enabled while one is saving, so a quick second change is queued, not lost.
 */
export function TimelineInspector({ item, label, fps, version, cuts, transitionGap, onEdit, clipInfo, gapDuration }: TimelineInspectorProps) {
  /** Accepted "automatic" requests for the length (Auto, Reset all): each one drops a refused length, also when the length stays the same. */
  const [resets, setResets] = useState(0);
  const save = (edit: TimelineEdit, resetsLength = edit.reset?.includes("durationFrames")) => void onEdit(edit).then((answer) => {
    if (answer && resetsLength) setResets((count) => count + 1);
  });
  const edited = new Set(item.edited);
  const field = (name: TimelineField, title: string, children: ReactNode, source?: ReactNode) => (
    <div className="timeline-field" data-field={name}>
      <div className="timeline-field-head">
        <span id={`timeline-${name}`}>{title}</span>
        {source ?? (edited.has(name) ? (
          <button
            type="button"
            aria-label={`Reset ${title.toLowerCase()} to automatic`}
            onClick={() => save({ reset: [name] })}
          >
            Auto
          </button>
        ) : (
          <span className="muted">auto</span>
        ))}
      </div>
      {children}
    </div>
  );
  const choices = (name: "motion" | "transition" | "fit" | "retime", options: readonly string[], current: string) => (
    <div className="segmented wrap" role="group" aria-labelledby={`timeline-${name}`}>
      {optionsWith(options, current).map((option) => (
        <button
          key={option}
          type="button"
          aria-pressed={option === current}
          onClick={() => option !== current && save({ [name]: option })}
        >
          {presetLabel(option)}
        </button>
      ))}
    </div>
  );

  return (
    <aside className="timeline-inspector" aria-label="Timeline item">
      <h3>Item — {label}</h3>
      {field(
        "durationFrames",
        "Duration",
        <>
          <DurationFields itemRef={item.ref} frames={item.durationFrames} fps={fps} version={version} resets={resets} onSet={(durationFrames) => onEdit({ durationFrames })} />
          {gapDuration ? (
            <p className="muted" data-testid="timeline-gap-duration-hint">
              {gapDuration.hint}
            </p>
          ) : null}
        </>,
      )}
      {gapDuration ? (
        <div className="timeline-field" data-field="gapDuration">
          <div className="timeline-field-head">
            <span id="timeline-gap-length">Gap length</span>
            <span className="muted">ripples later items</span>
          </div>
          <DurationFields
            itemRef={item.ref}
            frames={gapDuration.lengthFrames}
            fps={fps}
            version={version}
            resets={resets}
            onSet={gapDuration.onSetLength}
            framesLabel="Gap length in frames"
            secondsLabel="Gap length in seconds"
          />
        </div>
      ) : null}
      {isClipItem(item) ? (
        <>
          {/* A clip plays its own frames: no camera motion or focus. */}
          {clipInfo ? <p className="muted" data-testid="timeline-clip-info">Clip · {clipInfo}</p> : null}
          {field("fit", "Fit", choices("fit", FITS, item.fit ?? "contain"))}
          {field("retime", "Timing", choices("retime", RETIMES, item.retime ?? "stretch"))}
        </>
      ) : (
        <>
          {field("motion", "Motion", choices("motion", MOTIONS, item.motion))}
          {field(
            "focus",
            "Focus",
            <FocusPicker item={item} cuts={cuts} onSet={(focus) => save({ focus })} />,
          )}
        </>
      )}
      {field(
        "transition",
        "Transition in",
        choices("transition", TRANSITIONS, item.transition),
        // Between two cuts the gap holds the transition, the same one Fill shows and sets.
        transitionGap && (
          <span className="muted" data-testid="timeline-transition-source">
            from the gap {transitionGap.label}{" "}
            <button type="button" aria-label="Clear the gap transition" onClick={() => save({ reset: ["transition"] })}>
              Clear
            </button>
          </span>
        ),
      )}
      {item.edited.length > 0 && (
        <button type="button" onClick={() => save({ reset: item.edited }, true)}>
          Reset all to automatic
        </button>
      )}
    </aside>
  );
}

/** A length as typed into one of the two fields. */
interface TypedLength {
  unit: "frames" | "seconds";
  text: string;
}

/**
 * The typed length. `refused` is set once the core refused it, with the saved length and the count of resets it
 * was refused over: when either changes, the refused length gives way to the saved one.
 */
interface LengthDraft extends FieldDraft<TypedLength> {
  refused?: { frames: number; resets: number };
}

/**
 * One length, in frames and in seconds. What is typed stays, with the cursor, until the project shown has it
 * (`fieldDraft.ts`). A refused length stays too, so that Save can try it again, but only until the saved length
 * changes (an edit elsewhere) or is made automatic: it must not hide the real one. What is still being typed is
 * never dropped.
 */
function DurationFields({
  itemRef,
  frames,
  fps,
  version,
  resets,
  onSet,
  framesLabel = "Duration in frames",
  secondsLabel = "Duration in seconds",
}: {
  /** The image or clip of the item: its own length, or that of the gap it is in. */
  itemRef: string;
  frames: number;
  fps: number;
  version: Scoped;
  /** Grows when the user made the item automatic again. */
  resets: number;
  onSet: (frames: number) => Promise<Scoped | null>;
  framesLabel?: string;
  secondsLabel?: string;
}) {
  const [draft, setDraft] = useState<LengthDraft>();
  /** The last request on its way: leaving the field right after Save joins it instead of sending it again. */
  const sent = useRef<{ frames: number; done: Promise<void> } | null>(null);
  /** The newest version an edit of these fields answered with; `frames` may be drawn from an older one. */
  const answered = useRef<Scoped | null>(null);
  /** The length and resets drawn now, for an answer that arrives later. */
  const drawn = useRef({ frames, resets });
  useLayoutEffect(() => {
    drawn.current = { frames, resets };
  });
  if (draft?.refused && (draft.refused.frames !== frames || draft.refused.resets !== resets)) {
    // Dropped for good, not hidden: it must not come back when the length returns to what it was.
    setDraft(undefined);
  }
  const framesOf = (length: TypedLength) => (length.unit === "frames" ? parseFrames(length.text) : secondsToFrames(length.text, fps));
  /** Typed in since the field was last left: a saved "1.5" stays "1.5" then, not "1.50" under the cursor. */
  const [editing, setEditing] = useState(false);
  const typed = typedValue(draft, version) ?? (editing && draft && framesOf(draft.value) === frames ? draft.value : undefined);
  const framesText = typed?.unit === "frames" ? typed.text : String(frames);
  const secondsText = typed?.unit === "seconds" ? typed.text : (frames / fps).toFixed(2);
  const type = (unit: TypedLength["unit"], text: string) => {
    setDraft({ value: { unit, text } });
    setEditing(true);
  };
  /** Saves the typed length; resolves once the fields are drawn with the outcome. A half-typed one stays unsaved. */
  const commit = async (): Promise<void> => {
    if (!draft || !isUnsaved(draft)) return;
    const length = draft.value;
    const value = framesOf(length);
    if (value === null) return;
    const same = (a: TypedLength, b: TypedLength) => framesOf(a) === framesOf(b);
    // Drawn at once: Save looks for unsaved drafts as soon as this resolves.
    const saved = (answer: Scoped) => flushSync(() => setDraft((now) => draftSaved(now, length, answer, same)));
    // The shown length is the saved one only when no edit is on its way or answered but not drawn yet.
    const latest = !sent.current && (!answered.current || typedValue({ value: true, saved: answered.current }, version) === undefined);
    if (value === frames && latest) {
      saved(version);
      return;
    }
    if (sent.current?.frames === value) return sent.current.done;
    /** Another edit of ours was on its way: the length it leads to is the one drawn when this one ends. */
    const overlapped = sent.current !== null;
    const send = async () => {
      const answer = await onSet(value);
      if (answer) answered.current = answer;
      if (sent.current !== request) {
        console.info("timeline: a length was answered after a newer one was sent; the newer one decides");
        return;
      }
      if (answer) {
        saved(answer);
        return;
      }
      console.info("timeline: a length was refused; it stays in its field until the saved one changes");
      // Refused over the length it was typed for: a change made elsewhere meanwhile already replaces it.
      const over = overlapped || drawn.current.resets !== resets ? drawn.current : { frames, resets };
      flushSync(() => setDraft((now) => (now && isUnsaved(now) && same(now.value, length) ? { value: now.value, refused: over } : now)));
    };
    const request: { frames: number; done: Promise<void> } = { frames: value, done: send() };
    sent.current = request;
    await request.done;
    if (sent.current === request) sent.current = null;
  };
  useProjectDraft(isUnsaved(draft), {
    label: "a length on the timeline",
    // Sends the length like leaving its field; the edit itself is tracked by the timeline's edit queue.
    commit,
    content: [draft?.value.unit, draft?.value.text],
    about: [itemRef],
  });
  /** Enter: what is not a length gives way to the saved one, and "1.5" is written "1.50". */
  const apply = () => {
    setEditing(false);
    if (draft && framesOf(draft.value) === null) setDraft(undefined);
    else void commit();
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    apply();
  };
  /**
   * Leaving a field applies it like Enter, except a length already refused: sending it again would only take
   * the error line away for a moment and move the button being clicked (Auto) from under the pointer. Enter and
   * Save try it again.
   */
  const leave = () => {
    if (draft?.refused) setEditing(false);
    else apply();
  };
  return (
    <div className="row">
      <form onSubmit={submit}>
        <label>
          <input
            type="number"
            min={1}
            step={1}
            value={framesText}
            aria-label={framesLabel}
            onChange={(event) => type("frames", event.target.value)}
            onBlur={leave}
          />{" "}
          frames
        </label>
      </form>
      <form onSubmit={submit}>
        <label>
          <input
            type="number"
            min={0}
            step={0.01}
            value={secondsText}
            aria-label={secondsLabel}
            onChange={(event) => type("seconds", event.target.value)}
            onBlur={leave}
          />{" "}
          s
        </label>
      </form>
    </div>
  );
}

function FocusPicker({
  item,
  cuts,
  onSet,
}: {
  item: TimelineItem;
  cuts: TimelineInspectorProps["cuts"];
  onSet: (focus: [number, number]) => void;
}) {
  const pick = (event: MouseEvent<HTMLButtonElement>) => {
    const image = event.currentTarget.querySelector("img");
    if (!image || event.detail === 0) return; // keyboard activation has no point
    const box = image.getBoundingClientRect();
    onSet(focusAt(event.clientX - box.left, event.clientY - box.top, box.width, box.height));
  };
  const [x = 0.5, y = 0.5] = item.focus ?? [];
  return (
    <>
      <button
        type="button"
        className="timeline-focus"
        aria-label="Set focus: click the point the camera centres on"
        onClick={pick}
      >
        <StageImage source={itemImage(item, cuts)} cssWidth={FOCUS_WIDTH} maxTier={512} className="timeline-focus-image" />
        <span className="timeline-focus-mark" style={{ left: `${x * 100}%`, top: `${y * 100}%` }} aria-hidden />
      </button>
      <span className="muted" data-testid="timeline-focus-value">
        {item.focus ? `${Math.round(x * 100)}%, ${Math.round(y * 100)}%` : "centre"}
      </span>
    </>
  );
}
