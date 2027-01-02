import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { Scoped } from "../../core/projectScope.ts";
import { type ProjectView, useTimelineActions } from "../../core/queries.ts";
import { trackProjectEdit } from "../../state/projectDrafts.ts";
import { TimelineInspector } from "./TimelineInspector.tsx";
import { TimelinePreview } from "./TimelinePreview.tsx";
import { type ItemKey, type TimelineEdit, clipInfo, droppedEditsText, gapDurationHint, gapTransitionSource, indexOfKey, isClipItem, itemGapContext, itemKey, itemSummary, presetLabel, totalFrames } from "./model.ts";
import { ExportPanel } from "./ExportPanel.tsx";
import "./timeline.css";

/** The timeline workspace; every edit and export names the opening of the project it was made in. */
export function TimelineWorkspace({ project: view }: { project: ProjectView }) {
  const { folder, project, untitled, timelineOutOfDate, opening } = view;
  // Every timeline change names the opening rendered when the user acted, also when it waits in the edit
  // queue behind another.
  const { build, editItem, setGapDuration } = useTimelineActions(folder);
  // The selection follows the item (by ref and occurrence), so it stays on it across rebuilds.
  const [selected, setSelected] = useState<ItemKey | null>(null);
  // Edits run one after another: a change made while another is saving is queued, not dropped.
  const queue = useRef<Promise<unknown>>(Promise.resolve());
  const buildFailed = useRef(false);
  useEffect(() => {
    buildFailed.current = build.isError;
  }, [build.isError]);
  const [playingIndex, setPlayingIndex] = useState(-1);
  const { cuts, timeline, settings } = project;
  const { fps } = settings;
  const cutNames = new Map(cuts.map((cut) => [cut.id, cut.name ?? cut.id]));
  const labelOf = (ref: string) => cutNames.get(ref) ?? (ref.split("/").at(-1) || ref);
  const total = totalFrames(timeline);
  const index = indexOfKey(timeline, selected);
  const current = index >= 0 ? timeline[index] : undefined;
  // The source label shows only while the gap really holds a transition (it may hold none yet).
  const cutIds = cuts.map((cut) => cut.id);
  const fromGap = gapTransitionSource(timeline, cutIds, project.gaps, index);
  const gapCtx = itemGapContext(timeline, cutIds, project.keys, index);
  const error = build.error ?? editItem.error ?? setGapDuration.error;
  const dropped = build.data?.droppedEdits ?? [];
  const rebuild = () => build.mutate({ opening }, { onSuccess: () => { editItem.reset(); setGapDuration.reset(); } });
  const building = build.isPending;

  // The timeline is built from the cuts and chosen in-betweens on open: the first time Timeline
  // shows a project with cuts and no timeline, it builds once (a failed build shows its error and
  // waits for the button). A build the core did not run because of a project switch is asked for again
  // after it, unless Timeline was left or there is a timeline by then.
  const autoBuilt = useRef(false);
  const needsBuild = timeline.length === 0 && cuts.length > 0;
  /** While there is a timeline to build: aborted when that is over. */
  const unbuilt = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    if (!needsBuild) return;
    const over = new AbortController();
    unbuilt.current = over;
    return () => {
      unbuilt.current = null;
      over.abort();
    };
  }, [needsBuild]);
  const { mutate: buildTimeline, reset: resetBuild } = build;
  useEffect(() => {
    if (!needsBuild || autoBuilt.current) return;
    autoBuilt.current = true;
    buildTimeline({ opening, stillUnbuilt: () => unbuilt.current?.signal ?? AbortSignal.abort() }, {
      onError: (reason) => {
        if (reason.name !== "AbortError") return;
        // Dropped before it ran: neither a failure to show nor the one automatic build.
        autoBuilt.current = false;
        resetBuild();
      },
    });
  }, [needsBuild, buildTimeline, resetBuild, opening]);

  const edit = (at: number, ref: string, change: TimelineEdit): Promise<Scoped | null> => {
    const finishEdit = trackProjectEdit();
    const run = queue.current.then(() => editItem.mutateAsync({ index: at, ref, ...change, opening })).finally(finishEdit);
    queue.current = run.catch(() => undefined);
    return run.then(
      (answer) => {
        if (buildFailed.current) build.reset(); // a stale build error no longer applies
        return answer;
      },
      () => null,
    );
  };

  const editGapLength = (after: string, before: string, durationFrames: number): Promise<Scoped | null> => {
    const finishEdit = trackProjectEdit();
    const run = queue.current
      .then(() => setGapDuration.mutateAsync({ after, before, durationFrames, opening }))
      .finally(finishEdit);
    queue.current = run.catch(() => undefined);
    return run.then(
      (answer) => {
        if (buildFailed.current) build.reset();
        return answer;
      },
      () => null,
    );
  };

  return (
    <section className="timeline-workspace pad" aria-labelledby="timeline-title">
      <header className="timeline-toolbar">
        <h2 id="timeline-title">Timeline</h2>
        {timeline.length > 0 && (
          <span className="muted">{(total / fps).toFixed(2)} s · {fps} fps</span>
        )}
        <button
          type="button"
          className="primary"
          disabled={cuts.length === 0 || building}
          onClick={rebuild}
        >
          {building ? "Building…" : timeline.length ? "Rebuild from cuts and chosen gaps" : "Build from cuts and chosen gaps"}
        </button>
      </header>
      {error && <p className="error" role="alert">{error.message}</p>}
      {timeline.length > 0 && timelineOutOfDate && (
        <p className="timeline-out-of-date" role="status" data-testid="timeline-out-of-date">
          The timeline is out of date: cuts, chosen images, keys or transitions changed since the last build.{" "}
          <button type="button" disabled={building} onClick={rebuild}>
            Rebuild
          </button>
        </p>
      )}
      {timeline.length > 0 && (
        <TimelinePreview timeline={timeline} cuts={cuts} gaps={project.gaps} settings={settings} onItemChange={setPlayingIndex} />
      )}
      {dropped.length > 0 && (
        <p className="timeline-dropped" role="status">
          The rebuild could not keep these edits of yours, because the item is no longer on the timeline or a key gives it another duration: {droppedEditsText(dropped, labelOf)}.{" "}
          <button type="button" onClick={() => build.reset()}>
            Dismiss
          </button>
        </p>
      )}
      {timeline.length === 0 ? (
        <p className="muted">
          {cuts.length === 0 ? "Add cuts in Arrange to build a timeline." : building ? "Building the timeline…" : "No timeline has been built."}
        </p>
      ) : (
        <div className="timeline-body">
          <ol className="timeline-track" aria-label="Main track" role="list">
            {timeline.map((item, at) => {
              const label = labelOf(item.ref);
              return (
                <li
                  key={at}
                  className="timeline-clip"
                  data-kind={isClipItem(item) ? "clip" : cutNames.has(item.ref) ? "cut" : "candidate"}
                  data-ref={item.ref}
                  data-edited={item.edited.length > 0 || undefined}
                  aria-current={at === playingIndex ? "true" : undefined}
                  style={{ width: `${(item.durationFrames / fps) * 100}px` }}
                  title={label}
                >
                  <button
                    type="button"
                    aria-pressed={at === index}
                    aria-label={`Select ${label}`}
                    onClick={() => setSelected(at === index ? null : itemKey(timeline, at))}
                  >
                    <strong>{label}</strong>
                    <span>{(item.durationFrames / fps).toFixed(2)} s · {itemSummary(item)}</span>
                    {item.transition !== "cut" && <span className="timeline-transition">{presetLabel(item.transition)} in</span>}
                  </button>
                </li>
              );
            })}
          </ol>
          {current ? (
            <TimelineInspector
              key={`${current.ref}:${selected?.occurrence ?? 0}`}
              item={current}
              label={labelOf(current.ref)}
              fps={fps}
              version={view}
              cuts={cuts}
              transitionGap={fromGap && { label: `${labelOf(fromGap[0])} → ${labelOf(fromGap[1])}` }}
              onEdit={(change) => edit(index, current.ref, change)}
              clipInfo={isClipItem(current) ? clipInfo(current.ref, project.gaps) : null}
              gapDuration={
                gapCtx
                  ? {
                      hint: gapDurationHint(gapCtx, labelOf),
                      lengthFrames: gapCtx.lengthFrames,
                      onSetLength: (durationFrames) => editGapLength(gapCtx.after, gapCtx.before, durationFrames),
                    }
                  : null
              }
            />
          ) : (
            <p className="muted timeline-hint">Select an item to set its duration, motion, focus and transition.</p>
          )}
        </div>
      )}
      <ExportPanel folder={folder} opening={opening} project={project} untitled={untitled} outOfDate={timelineOutOfDate} building={building} onRebuild={rebuild} />
    </section>
  );
}
