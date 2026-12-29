import { type KeyboardEvent, useEffect, useMemo, useRef, useState } from "react";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { type PreviewClip, openPreviewClip } from "./clip-reader.ts";
import { type GapClipLike, findGapClip } from "./model.ts";
import {
  type Cut,
  type Size,
  type TimelineItem,
  clipFramesAt,
  drawTimelineFrame,
  formatTimecode,
  frameItem,
  itemAt,
  itemSource,
  preloadWindow,
  previewImageWidth,
  stageSize,
  totalFrames,
} from "./preview-model.ts";

interface Decode {
  abort: AbortController;
  /** undefined while loading, null when the image or clip could not be loaded. */
  image: ImageBitmap | null | undefined;
  /** For a clip item: its frames, decoded as the playhead asks for them. */
  clip?: PreviewClip | null | undefined;
}

/** What to load for a timeline item: an image, or a clip played at its own fps. */
interface Source {
  url: string;
  clip?: { ref: string; fps: number };
}

/** A failed image is requested again this many times (after 1 s, 2 s, …) while it is still wanted. */
const IMAGE_RETRIES = 3;

export interface TimelinePreviewProps {
  timeline: readonly TimelineItem[];
  cuts: readonly Cut[];
  /** The project's gaps, for the frame count and fps of clip items. */
  gaps?: readonly { clip?: GapClipLike | null; children?: readonly unknown[] }[];
  settings: { width: number; height: number; fps: number };
  /** Called when the playing item changes (its timeline index). */
  onItemChange?: (index: number) => void;
}

/**
 * Fast on-screen preview (FR-16): draws the saved timeline on a canvas from size-aware
 * thumbnails, with each item's duration, motion and transition. Decodes only the items around
 * the playhead (one behind, two ahead, wrapping to the start when looping) and releases the rest.
 */
export function TimelinePreview({ timeline: saved, cuts, gaps = [], settings, onItemChange }: TimelinePreviewProps) {
  const client = useCoreClient();
  const { fps } = settings;
  // The core supplies contiguous start frames. Attach the playback data for gap clips.
  const timeline = useMemo(
    () => saved.map((item) => frameItem(item, item.kind === "clip" ? findGapClip(item.ref, gaps) : null, fps)),
    [fps, gaps, saved],
  );
  const total = totalFrames(timeline);
  const [frame, setFrame] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [loop, setLoop] = useState(false);
  const [box, setBox] = useState<Size>({ width: 0, height: 0 });
  const [decoded, setDecoded] = useState(0);
  const [retried, setRetried] = useState(0);
  const [dpr, setDpr] = useState(() => (typeof window === "undefined" ? 1 : window.devicePixelRatio || 1));
  const [drawn, setDrawn] = useState<number | null>(null);
  const [clipFrame, setClipFrame] = useState<number | null>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const images = useRef(new Map<string, Decode>());
  const attempts = useRef(new Map<string, number>());
  const retryTimers = useRef(new Set<number>());
  const frameRef = useRef(0);
  const shown = Math.max(0, Math.min(frame, total - 1));
  const index = itemAt(timeline, shown);
  const item = timeline[index];

  const stage = stageSize(box, settings);
  const sources = useMemo(() => {
    const byId = new Map(cuts.map((cut) => [cut.id, cut]));
    const size = { width: stage.width, height: stage.height };
    return timeline.map(({ ref, motion, kind, clip }): Source => {
      // A clip item plays its clip file as it is (no thumbnails), frame by frame.
      if (kind === "clip") return { url: client.clipUrl(ref), clip: { ref, fps: clip?.fps ?? fps } };
      const source = itemSource(ref, byId);
      const width = previewImageWidth(size, dpr, motion);
      return {
        url: source.kind === "cut"
          ? client.imageUrl(source.cutId, width, { derived: Boolean(source.derived) })
          : client.fileUrl(source.relPath, width),
      };
    });
  }, [client, cuts, dpr, fps, stage.height, stage.width, timeline]);
  const urls = useMemo(() => sources.map((source) => source.url), [sources]);

  // Follow the device pixel ratio when the window moves to another monitor or the zoom changes.
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const query = window.matchMedia(`(resolution: ${dpr}dppx)`);
    const changed = () => setDpr(window.devicePixelRatio || 1);
    query.addEventListener("change", changed);
    return () => query.removeEventListener("change", changed);
  }, [dpr]);

  useEffect(() => {
    const element = boxRef.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) => {
      if (!entry) return;
      const { width, height } = entry.contentRect;
      setBox((old) => (old.width === width && old.height === height ? old : { width, height }));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  // Keep the images around the playhead; release the rest.
  useEffect(() => {
    if (!stage.width) return;
    const cache = images.current;
    const wanted = new Map(preloadWindow(sources.length, index, loop).map((i) => [sources[i]!.url, sources[i]!]));
    for (const [url, entry] of cache) {
      if (wanted.has(url)) continue;
      entry.abort.abort();
      entry.image?.close();
      entry.clip?.close();
      cache.delete(url);
    }
    for (const [url, source] of wanted) {
      if (cache.has(url)) continue;
      const entry: Decode = { abort: new AbortController(), image: undefined };
      cache.set(url, entry);
      const redraw = () => setDecoded((count) => count + 1);
      const loaded: Promise<void> = source.clip
        ? openPreviewClip(url, source.clip.ref, source.clip.fps, entry.abort.signal, redraw).then((clip) => {
            if (entry.abort.signal.aborted) clip.close();
            else entry.clip = clip;
          })
        : fetch(url, { signal: entry.abort.signal })
            .then((response) => {
              if (!response.ok) throw new Error("Image request failed");
              return response.blob();
            })
            .then((blob) => createImageBitmap(blob))
            .then((image) => {
              if (entry.abort.signal.aborted) image.close();
              else entry.image = image;
            });
      loaded
        .then(() => undefined, () => {
          entry.image = null;
          entry.clip = null;
          const tries = (attempts.current.get(url) ?? 0) + 1;
          attempts.current.set(url, tries);
          if (entry.abort.signal.aborted || tries > IMAGE_RETRIES) return;
          // Forget the failure after a pause; the next pass requests it again if it is still wanted.
          const timer = window.setTimeout(() => {
            retryTimers.current.delete(timer);
            if (images.current.get(url) !== entry) return;
            images.current.delete(url);
            setRetried((count) => count + 1);
          }, tries * 1000);
          retryTimers.current.add(timer);
        })
        .finally(() => {
          if (!entry.abort.signal.aborted) setDecoded((count) => count + 1);
        });
    }
  }, [index, loop, retried, sources, stage.width]);

  useEffect(() => () => {
    for (const timer of retryTimers.current) window.clearTimeout(timer);
    for (const entry of images.current.values()) {
      entry.abort.abort();
      entry.image?.close();
      entry.clip?.close();
    }
    images.current.clear();
  }, []);

  // Draw the current frame.
  useEffect(() => {
    const surface = canvas.current;
    const context = surface?.getContext("2d");
    if (!surface || !context || !stage.width || !stage.height) return;
    const width = Math.round(stage.width * dpr);
    const height = Math.round(stage.height * dpr);
    if (surface.width !== width) surface.width = width;
    if (surface.height !== height) surface.height = height;
    // Clip items draw the clip frame for this frame, or the nearest decoded one while it decodes.
    let exact = true;
    let current: number | null = null;
    for (const { index: at, sourceFrame } of clipFramesAt(timeline, shown, fps)) {
      images.current.get(urls[at]!)?.clip?.request(sourceFrame);
    }
    const complete = drawTimelineFrame<ImageBitmap>(context, { width, height }, timeline, shown,
      (at) => images.current.get(urls[at]!)?.image,
      {
        fps,
        frame: (at, sourceFrame) => {
          const found = images.current.get(urls[at]!)?.clip?.peek(sourceFrame);
          if (!found?.exact) exact = false;
          else if (at === index) current = sourceFrame;
          return found?.image;
        },
        backdrop: () => null,
      });
    setDrawn(complete && exact ? shown : null);
    setClipFrame(complete && exact ? current : null);
  }, [decoded, dpr, fps, index, shown, stage.height, stage.width, timeline, urls]);

  useEffect(() => {
    frameRef.current = shown;
  }, [shown]);

  // Playback clock: frames follow wall time, so a slow draw drops frames instead of slowing down.
  useEffect(() => {
    if (!playing || total === 0) return;
    const start = frameRef.current >= total - 1 ? 0 : frameRef.current;
    const t0 = performance.now();
    let handle = 0;
    const tick = (now: number) => {
      // A frame's timestamp can be slightly earlier than t0.
      let next = start + Math.max(0, Math.floor(((now - t0) * fps) / 1000));
      if (next >= total) {
        if (!loop) {
          setFrame(total - 1);
          setPlaying(false);
          return;
        }
        next %= total;
      }
      setFrame(next);
      handle = requestAnimationFrame(tick);
    };
    setFrame(start);
    handle = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(handle);
  }, [fps, loop, playing, total]);

  useEffect(() => {
    if (index >= 0) onItemChange?.(index);
  }, [index, onItemChange]);

  const seek = (to: number) => {
    setPlaying(false);
    setFrame(Math.max(0, Math.min(to, total - 1)));
  };
  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    const target = event.target as HTMLElement;
    if (event.key !== " " || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (target.closest("button, input, select, textarea")) return;
    event.preventDefault();
    // Holding Space must not flicker between play and pause.
    if (event.repeat) return;
    setPlaying((value) => !value);
  };

  if (total === 0) return null;
  const itemLabel = item
    ? `${cuts.find((cut) => cut.id === item.ref)?.name ?? item.ref.split("/").at(-1) ?? item.ref} · ${
        item.kind === "clip" ? `clip · ${item.fit ?? "contain"} · ${item.retime ?? "stretch"}` : item.motion.replaceAll("_", " ")
      }${index > 0 ? ` · ${item.transition}` : ""}`
    : "";

  return (
    <section className="timeline-preview" aria-label="Preview" onKeyDown={onKeyDown}>
      <header className="timeline-preview-header">
        <h3>Preview</h3>
        <span className="muted" title="Drawn in the UI from thumbnails; a render plugin's output may differ.">
          Fast (on screen) · approximate
        </span>
      </header>
      <div ref={boxRef} className="timeline-preview-box" tabIndex={0} aria-label="Preview stage, Space plays or pauses">
        <canvas
          ref={canvas}
          className="timeline-preview-stage"
          style={{ width: stage.width, height: stage.height }}
          aria-label="Timeline preview"
          data-frame={shown}
          data-item={index}
          data-ref={item?.ref}
          data-drawn={drawn ?? undefined}
          data-clip-frame={clipFrame ?? undefined}
        />
      </div>
      <div className="timeline-preview-controls">
        <button type="button" aria-label="Go to start" onClick={() => seek(0)}>⏮</button>
        {/* aria-disabled instead of disabled: a disabled button would drop keyboard focus at the ends. */}
        <button type="button" aria-label="Previous item" aria-disabled={index <= 0}
          onClick={() => index > 0 && seek(timeline[index - 1]!.timeFrames)}>◀◀</button>
        <button type="button" className="primary" onClick={() => setPlaying(!playing)}>{playing ? "Pause" : "Play"}</button>
        <button type="button" aria-label="Next item" aria-disabled={index >= timeline.length - 1}
          onClick={() => index < timeline.length - 1 && seek(timeline[index + 1]!.timeFrames)}>▶▶</button>
        <button type="button" aria-label="Go to end" onClick={() => seek(total - 1)}>⏭</button>
        <label>
          <input type="checkbox" checked={loop} onChange={(event) => setLoop(event.target.checked)} /> Loop
        </label>
        <input
          type="range"
          className="timeline-preview-scrub"
          aria-label="Preview position"
          min={0}
          max={total - 1}
          step={1}
          value={shown}
          onChange={(event) => seek(Number(event.target.value))}
        />
        <span className="timeline-preview-time" aria-label="Preview time">
          {formatTimecode(shown, fps)} / {formatTimecode(total, fps)}
        </span>
      </div>
      <p className="muted timeline-preview-item">{itemLabel}</p>
    </section>
  );
}
