import { type FormEvent, type KeyboardEvent, type PointerEvent, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { flushSync } from "react-dom";
import { type ProjectView, useGapActions, useProject } from "../../core/queries.ts";
import { applyTracker, useProjectDraft } from "../../state/projectDrafts.ts";
import { reportDropped, useDroppedWithGap } from "./useDroppedWithGap.ts";
import {
  type KeyMove, type TypedOffsets, goneKeyOffsets, keepOffset, liveOffsets, offsetConflictShown, offsetsAfterFailedMove, offsetsAfterMove, offsetsLabel, takeSavedOffset, typeOffset, unappliedOffsets,
} from "./keyOffsets.ts";
import { type GapPair, activeGapList, clampKeyTime, gapEnds, gapPositions, keyMoveRange, movedKeyFrames } from "./model.ts";
import { wroteNothing } from "./promptFields.ts";

interface Drag {
  keyId: string;
  pointerId: number;
  startX: number;
  startTime: number;
  framesPerPixel: number;
}

/** Pending key moves by project opening, so switching away and back during a Move keeps the target position. */
const pendingMoves = new Map<string, KeyMove>();
const pendingMoveListeners = new Set<() => void>();
const notifyPendingMoves = () => {
  for (const listener of pendingMoveListeners) listener();
};
const subscribePendingMoves = (listener: () => void) => {
  pendingMoveListeners.add(listener);
  return () => {
    pendingMoveListeners.delete(listener);
  };
};

/**
 * The gap and its key positions in the newest project the UI holds. The workspace is drawn with a saved change only a
 * timer later than the answer arrives, but the end of a move is drawn at once (`flushSync` in `move`): with the
 * workspace's project, the markers went back to their old positions until that timer. A gap that is gone in the newest
 * project of the same opening is marked `gapGone` so the strip does not briefly flash the old key positions before the
 * workspace unmounts it.
 */
function useLatestGap(drawnPair: GapPair, drawnProject: ProjectView) {
  const saved = useProject().data;
  return useMemo(() => {
    const latest = saved?.opening === drawnProject.opening ? saved : drawnProject;
    const found = activeGapList(latest).find((gap) => gap.key === drawnPair.key);
    const gapGone = saved?.opening === drawnProject.opening && !found;
    const [pair, view] = found ? [found, latest] : [drawnPair, drawnProject];
    return { pair, positions: gapPositions(view.project, pair), revision: view.revision, gapGone };
  }, [saved, drawnPair, drawnProject]);
}

/** One dropped key offset, either with its gap or when only the key is gone. */
const droppedOffset = (gap: string, id: string, text: string, reason?: "gap" | "key") =>
  ({ gap, what: `the offset of key ${id}`, text, ...(reason ? { reason } : {}) });

/**
 * Key positions of the active gap (docs/plan.md §7 rule 3): a strip from cut A to cut B with one
 * marker per accepted key, dragged (or nudged with the arrow keys) to move the key, and a numeric offset
 * field. Both stop at the neighbouring keys and the parent gap's ends; keys of the right child gap move
 * with the key, because their offsets are relative to it. The core checks the move again and its
 * refusal is shown here. What is typed for one key stays while others are typed or moved, until its own
 * Move (keyOffsets.ts). When its key is moved by something else meanwhile, a line asks which of the two offsets
 * to keep, and Move, drag and nudge are off for that key until then. `drawnPair` is the gap as the workspace drew it
 * from `drawnProject`; the strip itself shows the newest project it can (`useLatestGap`) and sends `drawnProject.opening`.
 */
export function KeyPositionStrip({ pair: drawnPair, project: drawnProject }: { pair: GapPair; project: ProjectView }) {
  const { pair, positions, revision, gapGone } = useLatestGap(drawnPair, drawnProject);
  const { setKeyTime } = useGapActions();
  // Send the opening of `drawnProject` (not `useShownOpening()`), so an interaction right after a switch before re-render
  // never sends a key from the previous project to the new opening.
  const { opening } = drawnProject;
  const trackRef = useRef<HTMLDivElement>(null);
  const [selectedByGap, setSelectedByGap] = useState<Record<string, string>>({});
  const [drag, setDrag] = useState<Drag | null>(null);
  const [draft, setDraft] = useState<{ keyId: string; timeFrames: number } | null>(null);
  const [typed, setTyped] = useState<TypedOffsets>({});
  /** The move the core has not answered; only one at a time. */
  const [moving, setMoving] = useState<KeyMove | null>(null);
  const pendingMove = useSyncExternalStore(subscribePendingMoves, () => pendingMoves.get(opening) ?? null);

  const [applies] = useState(applyTracker);

  const { keys, span } = positions;
  const offsets = liveOffsets(typed, keys, revision, moving);
  if (offsets !== typed) {
    // Kept in the state, not only worked out: one that is left out must not come back with a later saved offset.
    const asked = Object.values(offsets).filter((offset) => offset.savedChanged).length;
    console.info(`fill: saved keys changed under typed offsets; ${Object.keys(typed).length - Object.keys(offsets).length} left out, ${asked} wait for the user's choice`);
    setTyped(offsets);
  }
  // A typed offset whose key went away while the gap stayed is named once with its text (held while its Move is in flight).
  const committedTyped = useRef<TypedOffsets>({});
  useEffect(() => {
    if (gapGone) return;
    const gone = goneKeyOffsets(committedTyped.current, keys, moving).map(({ id, text }) => droppedOffset(pair.key, id, text, "key"));
    committedTyped.current = typed;
    reportDropped(gone);
  }, [typed, keys, pair.key, moving, gapGone]);
  const offsetsRef = useRef<TypedOffsets>(offsets);
  useLayoutEffect(() => {
    offsetsRef.current = offsets;
  });
  const unapplied = unappliedOffsets(offsets, moving, keys);
  useProjectDraft(unapplied.length > 0, {
    label: offsetsLabel(unapplied), content: unapplied.flatMap((id) => [id, offsets[id]?.text]), about: gapEnds(pair.key), gapOnly: true, applying: applies.pending,
  });
  // The one a Move is applying is named only if that fails.
  const reportDroppedWithGap = useDroppedWithGap(pair, opening, () => unapplied.flatMap((id) => {
    const text = offsets[id]?.text;
    return text === undefined || (moving?.keyId === id && text === String(moving.to)) ? [] : [droppedOffset(pair.key, id, text)];
  }));
  if (gapGone || keys.length === 0) return null;
  const selected = keys.find((key) => key.id === selectedByGap[pair.key]) ?? keys[0]!;
  const range = keyMoveRange(pair, positions, selected.id);
  const moveInFlight = setKeyTime.isPending || pendingMove !== null;
  const shown = draft ?? (pendingMove ? { keyId: pendingMove.keyId, timeFrames: pendingMove.to } : null);
  const shownRange = shown ? keyMoveRange(pair, positions, shown.keyId) : undefined;
  const frames = shown && shownRange ? movedKeyFrames(positions, shownRange, shown.timeFrames) : undefined;
  const frameOf = (id: string, fallback: number) => frames?.get(id) ?? fallback;

  const select = (keyId: string) => setSelectedByGap((prev) => ({ ...prev, [pair.key]: keyId }));
  const move = (keyId: string, timeFrames: number, applyTyped: boolean) => {
    const from = keys.find((key) => key.id === keyId)?.timeFrames;
    if (from === undefined || from === timeFrames) return;
    const sending: KeyMove = { keyId, from, to: timeFrames };
    if (!applyTyped && !unapplied.includes(keyId)) {
      committedTyped.current = takeSavedOffset(committedTyped.current, keyId);
      setTyped((now) => takeSavedOffset(now, keyId));
    }
    const sent = applyTyped ? offsets[keyId] : undefined;
    pendingMoves.set(opening, sending);
    notifyPendingMoves();
    setMoving(sending);
    const clearPending = () => {
      if (pendingMoves.get(opening) === sending) {
        pendingMoves.delete(opening);
        notifyPendingMoves();
      }
    };
    const send = async () => {
      try {
        const answer = await setKeyTime.mutateAsync({ opening, keyId, timeFrames });
        // Drawn at once: leaving looks for drafts as soon as this resolves. Only this key's offset is applied; one typed
        // since, and those of the other keys, stay. Update `committedTyped` too so an answer missing the moved key
        // does not report the applied offset as dropped.
        committedTyped.current = offsetsAfterMove(committedTyped.current, sending, sent, answer.revision);
        flushSync(() => {
          clearPending();
          setTyped((now) => offsetsAfterMove(now, sending, sent, answer.revision));
          setMoving(null);
        });
      } catch (error) {
        flushSync(() => {
          clearPending();
          if (!wroteNothing(error)) setTyped((now) => offsetsAfterFailedMove(now, sending));
          setMoving(null);
        });
        throw error;
      }
    };
    // Refused: `setKeyTime.error` says why below, and what was typed stays in its field.
    applies.track(send()).catch(() => {
      console.info("fill: a key was not moved; what was typed for it stays");
      // Only report if `sent` was still the active offset (skipped by unmount while Move was in flight).
      if (sent && offsetsRef.current[keyId] === sent) reportDroppedWithGap([droppedOffset(pair.key, keyId, sent.text)]);
    });
  };

  const onPointerDown = (event: PointerEvent<HTMLDivElement>, keyId: string) => {
    select(keyId);
    const keyRange = keyMoveRange(pair, positions, keyId);
    const width = trackRef.current?.getBoundingClientRect().width ?? 0;
    if (!keyRange || span === undefined || width <= 0 || moveInFlight || offsetConflictShown(offsets[keyId], keyRange.timeFrames)) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    setDrag({ keyId, pointerId: event.pointerId, startX: event.clientX, startTime: keyRange.timeFrames, framesPerPixel: span / width });
    setDraft({ keyId, timeFrames: keyRange.timeFrames });
  };
  const onPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const keyRange = keyMoveRange(pair, positions, drag.keyId);
    if (!keyRange) return;
    const wanted = drag.startTime + (event.clientX - drag.startX) * drag.framesPerPixel;
    setDraft({ keyId: drag.keyId, timeFrames: clampKeyTime(keyRange, wanted) });
  };
  const endDrag = (event: PointerEvent<HTMLDivElement>, commit: boolean) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    if (commit && draft) move(draft.keyId, draft.timeFrames, false);
    setDrag(null);
    setDraft(null);
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>, keyId: string) => {
    const keyRange = keyMoveRange(pair, positions, keyId);
    if (!keyRange || moveInFlight || offsetConflictShown(offsets[keyId], keyRange.timeFrames)) return;
    const steps: Record<string, number> = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1, PageDown: -10, PageUp: 10 };
    let wanted: number | undefined;
    if (event.key in steps) wanted = keyRange.timeFrames + steps[event.key]!;
    else if (event.key === "Home") wanted = keyRange.min;
    else if (event.key === "End" && keyRange.max !== undefined) wanted = keyRange.max;
    if (wanted === undefined) return;
    event.preventDefault();
    move(keyId, clampKeyTime(keyRange, wanted), false);
  };

  /** The two answers when the saved offset of `key` changed under what is typed for it. Keeping it moves nothing yet. */
  const choose = (key: { id: string; timeFrames: number }, keep: boolean) => {
    console.info(`fill: the user ${keep ? "keeps a typed key offset over" : "takes"} the saved one`);
    setTyped((now) => (keep ? keepOffset(now, key) : takeSavedOffset(now, key.id)));
  };

  const typedText = offsets[selected.id]?.text;
  const savedChanged = offsets[selected.id]?.savedChanged === true;
  const fieldText = typedText ?? String(selected.timeFrames);
  const fieldValue = Number(fieldText);
  const fieldValid = range !== undefined && fieldText.trim() !== "" && Number.isSafeInteger(fieldValue) &&
    fieldValue === clampKeyTime(range, fieldValue);
  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (fieldValid && !savedChanged && !moveInFlight) move(selected.id, fieldValue, true);
  };
  const noRoom = range !== undefined && range.max !== undefined && range.max < range.min;

  return (
    <section className="key-strip-section" data-testid="key-strip-section" aria-label="Key positions">
      <div className="section-head">
        <span className="label">Key positions ({keys.length})</span>
        <form className="key-offset" onSubmit={onSubmit}>
          <label className="inline-field">
            Key {selected.id} offset
            <input
              type="number"
              data-testid="key-offset-input"
              min={range?.min}
              max={range?.max}
              value={fieldText}
              // Another key's Move can leave no room for an offset typed before: it can still be corrected.
              disabled={!range || (noRoom && typedText === undefined)}
              onChange={(event) => {
                const { value } = event.target;
                setTyped((now) => typeOffset(now, selected, value));
              }}
            />
          </label>
          <span className="muted" data-testid="key-offset-range">
            {range && !noRoom
              ? `frames ${range.min}${range.max === undefined ? "+" : `–${range.max}`} from the gap start`
              : "no room to move"}
          </span>
          <button type="submit" className="mini" data-testid="key-offset-apply"
            disabled={!fieldValid || savedChanged || noRoom || moveInFlight || fieldValue === selected.timeFrames}>
            Move
          </button>
        </form>
      </div>
      {keys.filter((key) => offsetConflictShown(offsets[key.id], key.timeFrames)).map((key) => (
        <div key={key.id} className="banner row" role="status" data-testid="saved-offset-changed" data-key={key.id}>
          <span>
            The saved offset of key {key.id} changed while you were editing (now {key.timeFrames}). Yours ({offsets[key.id]?.text || "empty"}) is kept and not applied.
          </span>
          <button type="button" disabled={moveInFlight} onClick={() => choose(key, true)}>
            Keep mine
          </button>
          <button type="button" disabled={moveInFlight} onClick={() => choose(key, false)}>
            Take the saved one
          </button>
        </div>
      ))}
      <div className="key-strip" ref={trackRef} data-testid="key-strip">
        <span className="key-strip-end start">A</span>
        <span className="key-strip-end end">B</span>
        {keys.map((key) => {
          const keyRange = key.id === selected.id ? range : keyMoveRange(pair, positions, key.id);
          const frame = frameOf(key.id, key.frameInGap);
          const offset = shown?.keyId === key.id ? shown.timeFrames : key.timeFrames;
          const waiting = unapplied.includes(key.id) ? offsets[key.id]?.text : undefined;
          const conflict = offsetConflictShown(offsets[key.id], key.timeFrames);
          const allTimed = keys.every((item) => item.timeFrames > 0);
          const left = span === undefined || !allTimed ? ((keys.indexOf(key) + 1) / (keys.length + 1)) * 100 : (frame / span) * 100;
          return (
            <div
              key={key.id}
              className={`key-marker${key.id === selected.id ? " selected" : ""}${drag?.keyId === key.id ? " dragging" : ""}${waiting === undefined ? "" : " typed"}`}
              role="slider"
              tabIndex={0}
              aria-label={`Key ${key.id} position`}
              aria-disabled={conflict || undefined}
              aria-valuemin={keyRange?.min}
              aria-valuemax={keyRange?.max}
              aria-valuenow={offset}
              aria-valuetext={`frame ${offset} of its gap, frame ${frame} from A${waiting === undefined ? "" : `; offset ${waiting || "(empty)"} typed, not moved yet`}${conflict ? "; choose which offset to keep first" : ""}`}
              title={conflict
                ? `Offset ${waiting || "(empty)"} typed, not moved yet; choose which offset to keep first`
                : waiting === undefined ? undefined : `Offset ${waiting || "(empty)"} typed, not moved yet`}
              data-testid="key-marker"
              data-key={key.id}
              data-frame={frame}
              style={{ left: `${Math.min(100, Math.max(0, left))}%` }}
              onPointerDown={(event) => onPointerDown(event, key.id)}
              onPointerMove={onPointerMove}
              onPointerUp={(event) => endDrag(event, true)}
              onPointerCancel={(event) => endDrag(event, false)}
              onFocus={() => select(key.id)}
              onKeyDown={(event) => onKeyDown(event, key.id)}
            >
              <span className="key-marker-label">{key.id}</span>
            </div>
          );
        })}
      </div>
      {setKeyTime.error ? (
        <p className="error" role="alert" data-testid="key-time-error">{setKeyTime.error.message}</p>
      ) : null}
    </section>
  );
}
