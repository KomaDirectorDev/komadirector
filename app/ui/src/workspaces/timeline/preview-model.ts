import type { Schema } from "@komadirector/core-client";
import { type FrameClip, type FrameItem, PAN_MARGIN, type Size, ZOOM_SCALE, ZOOM_TRANSITION_SCALE } from "@komadirector/timeline-frame";
import type { ImageSource } from "../fill/model.ts";
import type { GapClipLike } from "./model.ts";

/**
 * Fast on-screen timeline preview (FR-16): the UI's helpers around the shared drawing code.
 *
 * Which images are on screen at a frame and where is decided by `@komadirector/timeline-frame`, the
 * same code `render.webcodecs` draws the export with, so the preview and the render place
 * every image the same way. This is the fast on-screen preview (drawn in
 * the UI from thumbnails); it approximates the render, which uses full-size images.
 */

export {
  IMAGE_SMOOTHING_QUALITY,
  PAN_MARGIN,
  TRANSITION_FRAMES,
  ZOOM_SCALE,
  clipFramesAt,
  clipSourceFrame,
  ZOOM_TRANSITION_SCALE,
  contiguous,
  drawTimelineFrame,
  ease,
  itemAt,
  placeImage,
  timelineFrame,
  totalFrames,
  transitionFrames,
  zoomRect,
  type ClipSources,
  type FrameClip,
  type FrameContext,
  type FrameItem,
  type FrameLayer,
  type Rect,
  type Size,
  type TimelineFrame,
} from "@komadirector/timeline-frame";

export type TimelineItem = Schema<"TimelineItem">;
export type Cut = Schema<"Cut">;

/** The fast preview never asks for more than this many device pixels of width per image. */
export const MAX_PREVIEW_WIDTH = 1024;

/** The stage's size in CSS pixels: the project's aspect ratio fitted into `box`. */
export function stageSize(box: Size, settings: Size): Size {
  if (box.width <= 0 || box.height <= 0) return { width: 0, height: 0 };
  const scale = Math.min(box.width / settings.width, box.height / settings.height);
  return { width: Math.floor(settings.width * scale), height: Math.floor(settings.height * scale) };
}

/**
 * Requested image width in device pixels, from the widest the image is drawn for its motion.
 * The image's own size is not known before it loads: static, zoom and tilt are drawn at most the
 * stage width times the largest zoom; a pan fills the stage height, so a wide panel is drawn wider
 * than the stage and gets the cap. Never above MAX_PREVIEW_WIDTH.
 */
export function previewImageWidth(stage: Size, dpr: number, motion: string): number {
  const safeDpr = Number.isFinite(dpr) && dpr > 0 ? dpr : 1;
  const drawn = PAN_MOTIONS.has(motion)
    ? MAX_PREVIEW_WIDTH
    : stage.width * safeDpr * Math.max(ZOOM_SCALE, PAN_MARGIN) * ZOOM_TRANSITION_SCALE;
  return Math.max(1, Math.min(MAX_PREVIEW_WIDTH, Math.ceil(drawn)));
}

const PAN_MOTIONS = new Set(["pan_rtl", "pan_left", "pan_ltr", "pan_right"]);

/** A timeline ref is a cut id (its derived image when it has one) or a project-relative image path. */
export function itemSource(ref: string, cuts: ReadonlyMap<string, Cut>): ImageSource {
  const cut = cuts.get(ref);
  return cut ? { kind: "cut", cutId: cut.id, derived: cut.derived !== null } : { kind: "file", relPath: ref };
}

/**
 * A saved timeline item as the shared drawing code plays it. A clip item draws its gap clip
 * with its fit and retime, like `render.webcodecs`; its frame count and fps come from the gap's
 * clip (the original, not an upscaled copy: the preview is small). Unknown counts play the first
 * frame; an unknown fps is the project's.
 */
export function frameItem<T extends Pick<TimelineItem, "kind" | "fit" | "retime" | "ref"> & FrameItem>(
  item: T,
  clip: GapClipLike | null,
  fps: number,
): T & { clip?: FrameClip | null | undefined } {
  if (item.kind !== "clip") return item;
  return {
    ...item,
    clip: {
      frames: clip?.frames ?? 1,
      fps: clip?.fps ?? fps,
      fit: item.fit ?? "contain",
      retime: item.retime ?? "stretch",
      backdrop: false,
    },
  };
}

/**
 * Items whose images should be ready around `index`: one behind (transitions) and two ahead.
 * With `loop`, the items ahead wrap to the start, so the first items are ready when playback wraps.
 */
export function preloadWindow(count: number, index: number, loop = false): number[] {
  const wanted = new Set<number>();
  if (index - 1 >= 0 && index - 1 < count) wanted.add(index - 1);
  for (let i = index; i <= index + 2; i++) {
    if (i >= 0 && i < count) wanted.add(i);
    else if (loop && i >= count && count > 0) wanted.add(i % count);
  }
  return [...wanted];
}

/** `m:ss.ff` with ff in frames, like an editor timecode. */
export function formatTimecode(frame: number, fps: number): string {
  const safe = Math.max(0, Math.floor(frame));
  const seconds = Math.floor(safe / fps);
  const frames = safe % fps;
  const pad = String(fps - 1).length;
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}.${String(frames).padStart(pad, "0")}`;
}
