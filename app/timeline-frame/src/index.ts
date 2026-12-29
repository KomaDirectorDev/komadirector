/**
 * Timeline frame drawing shared by the UI's fast preview (FR-16) and the `render.webcodecs`
 * export (FR-17): (timeline, frame) -> what is drawn where. Pure apart from the 2D context
 * `drawTimelineFrame` draws on, and free of DOM, Node and shell APIs, so a browser page, a worker
 * and an offscreen Electron renderer all draw the same pixels.
 *
 * Unknown motion and transition names are drawn as `static` and `cut`, as `TimelineEntry` asks of
 * renderers.
 *
 * A clip item (render timeline v2, `ClipEntry` in the core) draws a frame of its clip
 * instead of an image: fitted into its region by `fit`, over an optional backdrop, at the clip frame
 * `retime` picks. Motion presets do not apply to clips.
 */

/** The fields of a timeline item that decide how it is drawn (`TimelineItem` in the core API). */
export interface FrameItem {
  durationFrames: number;
  /** First frame of the item. See `contiguous`. */
  timeFrames: number;
  motion: string;
  transition: string;
  /** Camera target in image fractions; centre when absent. */
  focus?: readonly number[] | null | undefined;
  /** Set for a clip item; its `motion` is then ignored. */
  clip?: FrameClip | null | undefined;
}

/** A rectangle of the output frame, in fractions of its width and height (`ClipRegion`). */
export interface ClipRegion {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** How a clip item is drawn (the drawing fields of the core's `ClipEntry`). */
export interface FrameClip {
  /** Frames in the clip file. */
  frames: number;
  /** The clip's own frame rate. */
  fps: number;
  /** `contain` fits the clip inside its region; `cover` fills the region and crops around `focus`. Unknown: contain. */
  fit: string;
  /** For `cover`: the point of the clip (fractions of its width and height) kept in view; centre when absent. */
  focus?: readonly [number, number] | null | undefined;
  /** Where in the output frame the clip goes; the whole frame when absent. */
  region?: ClipRegion | null | undefined;
  /** `stretch` spreads every clip frame over the item; `hold` plays at the clip's fps and holds its last frame. Unknown: stretch. */
  retime: string;
  /** Whether the item has a backdrop image, drawn letterboxed under the clip. */
  backdrop: boolean;
}

/** Length of a `fade` or `zoom` transition in frames: `render.fake-gif`'s default `fade_frames`. */
export const TRANSITION_FRAMES = 6;
/** How images are scaled when drawn, by the preview and the export alike. */
export const IMAGE_SMOOTHING_QUALITY: ImageSmoothingQuality = "low";
/** Extra scale that leaves room for a pan or tilt along an axis the image already fits. */
export const PAN_MARGIN = 1.15;
/** End scale of `zoom_in` (start of `zoom_out`). */
export const ZOOM_SCALE = 1.15;
/** Start scale of the incoming item in a `zoom` transition. */
export const ZOOM_TRANSITION_SCALE = 1.2;

export interface Size {
  width: number;
  height: number;
}

export interface Rect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface FrameLayer {
  /** Index in the timeline. */
  index: number;
  /** 0 at the item's first frame, 1 at its last. */
  progress: number;
  /** Frame within the item: 0 at its first frame (a clip item draws the clip frame for it). */
  frame: number;
  opacity: number;
  /** Extra scale around the stage centre (the `zoom` transition). */
  zoom: number;
}

export interface TimelineFrame {
  /** The item that owns this frame, or -1 for an empty timeline. */
  index: number;
  /** Back to front. */
  layers: FrameLayer[];
}

/**
 * The timeline as a render plugin plays it: items back to back in list order (`RenderTimeline`
 * has no start times), so each `timeFrames` becomes the sum of the durations before it.
 */
export function contiguous<T extends FrameItem>(timeline: readonly T[]): T[] {
  let start = 0;
  return timeline.map((item) => {
    const placed = item.timeFrames === start ? item : { ...item, timeFrames: start };
    start += item.durationFrames;
    return placed;
  });
}

/** One past the last frame of the timeline. */
export function totalFrames(timeline: readonly FrameItem[]): number {
  return timeline.reduce((end, item) => Math.max(end, item.timeFrames + item.durationFrames), 0);
}

/** The item playing at `frame`: the last one that has started. Past the end, the last item. */
export function itemAt(timeline: readonly FrameItem[], frame: number): number {
  let found = -1;
  for (let i = 0; i < timeline.length; i++) {
    if (timeline[i]!.timeFrames <= frame) found = i;
  }
  return found;
}

/** A transition never runs longer than the item it starts (as in `render.fake-gif`). */
export function transitionFrames(durationFrames: number): number {
  return Math.max(1, Math.min(durationFrames, TRANSITION_FRAMES));
}

function progressIn(item: FrameItem, frame: number): number {
  if (item.durationFrames <= 1) return 1;
  return clamp01((frame - item.timeFrames) / (item.durationFrames - 1));
}

/** What to draw at `frame`. A transition blends into the item it starts, over that item's first frames. */
export function timelineFrame(timeline: readonly FrameItem[], frame: number): TimelineFrame {
  const index = itemAt(timeline, frame);
  if (index < 0) return { index, layers: [] };
  const item = timeline[index]!;
  const local = frame - item.timeFrames;
  const at = Math.min(Math.max(0, local), item.durationFrames - 1);
  const current: FrameLayer = { index, progress: progressIn(item, frame), frame: at, opacity: 1, zoom: 1 };
  const length = transitionFrames(item.durationFrames);
  if (index === 0 || local >= length || (item.transition !== "fade" && item.transition !== "zoom")) {
    return { index, layers: [current] };
  }
  // Same blend steps as render.fake-gif: (f + 1) / (n + 1), so neither end shows a single image.
  const alpha = (local + 1) / (length + 1);
  const before = timeline[index - 1]!;
  const previous: FrameLayer = { index: index - 1, progress: 1, frame: before.durationFrames - 1, opacity: 1, zoom: 1 };
  const zoom = item.transition === "zoom" ? ZOOM_TRANSITION_SCALE + (1 - ZOOM_TRANSITION_SCALE) * alpha : 1;
  return { index, layers: [previous, { ...current, opacity: alpha, zoom }] };
}

/** Smoothstep easing, so motion starts and ends gently. */
export function ease(t: number): number {
  const x = clamp01(t);
  return x * x * (3 - 2 * x);
}

/**
 * Where the image goes on the stage for a motion preset at `progress`.
 * Static and zoom use the fit-inside scale as their base. A pan or tilt fills the stage along the other axis and
 * travels across the overflow (manga reads right to left, so `pan_rtl` starts on the right).
 * Focus shifts the crop as close to the target as the overflow allows. A pan or tilt still
 * travels edge to edge, passing through the focus at its midpoint.
 */
export function placeImage(
  stage: Size,
  image: Size,
  motion: string,
  progress: number,
  focus?: readonly number[] | null,
): Rect {
  const contain = Math.min(stage.width / image.width, stage.height / image.height);
  const t = ease(progress);
  let scale = contain;
  let along: "x" | "y" | null = null;
  let from = 0.5;
  let to = 0.5;
  switch (motion) {
    case "zoom_in":
      scale = contain * (1 + (ZOOM_SCALE - 1) * t);
      break;
    case "zoom_out":
      scale = contain * (ZOOM_SCALE + (1 - ZOOM_SCALE) * t);
      break;
    case "pan_rtl":
    case "pan_left":
    case "pan_ltr":
    case "pan_right":
      scale = Math.max(stage.height / image.height, contain * PAN_MARGIN);
      along = "x";
      [from, to] = motion === "pan_rtl" || motion === "pan_left" ? [1, 0] : [0, 1];
      break;
    case "tilt_down":
    case "tilt_up":
      scale = Math.max(stage.width / image.width, contain * PAN_MARGIN);
      along = "y";
      [from, to] = motion === "tilt_down" ? [0, 1] : [1, 0];
      break;
  }
  const width = image.width * scale;
  const height = image.height * scale;
  // `at` 0 shows the image's left (top) edge, 1 its right (bottom) edge; 0.5 centres it.
  const at = from + (to - from) * t;
  const [fx = 0.5, fy = 0.5] = focus ?? [];
  const x = imageOffset(stage.width, width, fx, along === "x" ? at : 0.5);
  const y = imageOffset(stage.height, height, fy, along === "y" ? at : 0.5);
  return { x, y, width, height };
}

function imageOffset(stage: number, image: number, focus: number, at: number): number {
  const spare = stage - image;
  if (focus === 0.5 || spare >= 0) return spare * at;
  const target = Math.min(0, Math.max(spare, stage / 2 - focus * image));
  // Interpolate from each edge to the target at the midpoint of the motion.
  return at <= 0.5 ? 2 * at * target : target + (2 * at - 1) * (spare - target);
}

/** Scale a rect around the stage centre. */
export function zoomRect(rect: Rect, stage: Size, zoom: number): Rect {
  if (zoom === 1) return rect;
  const cx = stage.width / 2;
  const cy = stage.height / 2;
  return {
    x: cx + (rect.x - cx) * zoom,
    y: cy + (rect.y - cy) * zoom,
    width: rect.width * zoom,
    height: rect.height * zoom,
  };
}

/**
 * The clip frame (0-based) a clip item shows at `frame` of the item, at the render's `fps`: the
 * same as the core's `ClipEntry.source_frame`. `stretch` spreads every clip frame evenly over the
 * item; `hold` plays the clip at its own fps and holds its last frame.
 */
export function clipSourceFrame(clip: Pick<FrameClip, "frames" | "fps" | "retime">, durationFrames: number, frame: number, fps: number): number {
  const index =
    clip.retime === "hold"
      ? Math.floor((frame * clip.fps) / fps)
      : Math.floor((frame * clip.frames) / Math.max(1, durationFrames));
  return Math.max(0, Math.min(clip.frames - 1, index));
}

/** The region of the stage a clip is drawn in, in whole pixels (the whole stage when it has none). */
export function clipRegionRect(stage: Size, region: ClipRegion | null | undefined): Rect {
  if (!region) return { x: 0, y: 0, width: stage.width, height: stage.height };
  const x = Math.round(region.x * stage.width);
  const y = Math.round(region.y * stage.height);
  return {
    x,
    y,
    width: Math.max(1, Math.min(stage.width - x, Math.round(region.width * stage.width))),
    height: Math.max(1, Math.min(stage.height - y, Math.round(region.height * stage.height))),
  };
}

/**
 * Where a clip frame of `source` size is drawn for its `fit` inside `region` (a rect of the stage):
 * `contain` scales it to fit inside, centred; `cover` scales it to fill the region and places
 * `focus` as close to the region's centre as the overflow allows, and the overflow is cropped to the
 * region (as `render.fake-gif` does).
 */
export function placeClip(region: Rect, source: Size, fit: string, focus?: readonly [number, number] | null): Rect {
  if (fit === "cover") {
    const scale = Math.max(region.width / source.width, region.height / source.height);
    const width = Math.max(region.width, source.width * scale);
    const height = Math.max(region.height, source.height * scale);
    const [fx, fy] = focus ?? [0.5, 0.5];
    const left = Math.min(Math.max(0, fx * width - region.width / 2), width - region.width);
    const top = Math.min(Math.max(0, fy * height - region.height / 2), height - region.height);
    return { x: region.x - left, y: region.y - top, width, height };
  }
  const scale = Math.min(region.width / source.width, region.height / source.height);
  const width = Math.max(1, Math.round(source.width * scale));
  const height = Math.max(1, Math.round(source.height * scale));
  return {
    x: region.x + Math.floor((region.width - width) / 2),
    y: region.y + Math.floor((region.height - height) / 2),
    width,
    height,
  };
}

function intersect(a: Rect, b: Rect): Rect {
  const x = Math.max(a.x, b.x);
  const y = Math.max(a.y, b.y);
  return {
    x,
    y,
    width: Math.max(0, Math.min(a.x + a.width, b.x + b.width) - x),
    height: Math.max(0, Math.min(a.y + a.height, b.y + b.height) - y),
  };
}

/** The part of a 2D canvas context that `drawTimelineFrame` uses (CanvasRenderingContext2D, OffscreenCanvas). */
export interface FrameContext<Image> {
  globalAlpha: number;
  imageSmoothingEnabled: boolean;
  imageSmoothingQuality: ImageSmoothingQuality;
  fillStyle: string | CanvasGradient | CanvasPattern;
  fillRect(x: number, y: number, width: number, height: number): void;
  drawImage(image: Image, x: number, y: number, width: number, height: number): void;
  save(): void;
  restore(): void;
  beginPath(): void;
  rect(x: number, y: number, width: number, height: number): void;
  clip(fillRule?: CanvasFillRule): void;
}

/** Where `drawTimelineFrame` gets the pictures of clip items. */
export interface ClipSources<Image> {
  /** The render's frame rate, for `hold` retiming. */
  fps: number;
  /** The decoded frame `sourceFrame` of the clip of item `index`, or undefined/null when it is not available. */
  frame(index: number, sourceFrame: number): Image | null | undefined;
  /** The decoded backdrop of item `index` (only asked for items whose clip has one). */
  backdrop(index: number): Image | null | undefined;
}

/** The clip frames drawn at `frame`: one per clip item on screen (see `itemsAt`). */
export function clipFramesAt(timeline: readonly FrameItem[], frame: number, fps: number): { index: number; sourceFrame: number }[] {
  return timelineFrame(timeline, frame).layers.flatMap((layer) => {
    const item = timeline[layer.index]!;
    return item.clip ? [{ index: layer.index, sourceFrame: clipSourceFrame(item.clip, item.durationFrames, layer.frame, fps) }] : [];
  });
}

/**
 * Draw one timeline frame: (timeline, frame) -> pixels, on a black stage of `size`.
 * `image(index)` returns the decoded image of a timeline item, or undefined/null when it is not
 * available (the preview draws what it has; the export never draws an incomplete frame). Clip items
 * take their pictures from `clips`; without it they count as not available.
 * Returns whether every layer was drawn.
 */
export function drawTimelineFrame<Image extends Size>(
  context: FrameContext<Image>,
  size: Size,
  timeline: readonly FrameItem[],
  frame: number,
  image: (index: number) => Image | null | undefined,
  clips?: ClipSources<Image>,
): boolean {
  // The same scaling filter on screen and in the export. "low" (bilinear) is the Canvas default;
  // "high" costs about three times the CPU per 1080x1920 frame in the export (measured).
  context.imageSmoothingEnabled = true;
  context.imageSmoothingQuality = IMAGE_SMOOTHING_QUALITY;
  context.globalAlpha = 1;
  context.fillStyle = "#000";
  context.fillRect(0, 0, size.width, size.height);
  let complete = true;
  for (const layer of timelineFrame(timeline, frame).layers) {
    const item = timeline[layer.index]!;
    if (item.clip) {
      if (!clips || !drawClip(context, size, item, item.clip, layer, clips)) complete = false;
      continue;
    }
    const source = image(layer.index);
    if (!source) {
      complete = false;
      continue;
    }
    const rect = zoomRect(placeImage(size, source, item.motion, layer.progress, item.focus), size, layer.zoom);
    context.globalAlpha = layer.opacity;
    context.drawImage(source, rect.x, rect.y, rect.width, rect.height);
  }
  context.globalAlpha = 1;
  return complete;
}

/**
 * One clip layer: the backdrop letterboxed over the stage except where the clip is, then the clip
 * frame cropped to its region. Drawing the backdrop around the clip rather than under it keeps a
 * fading layer one picture thick. Returns whether everything was drawn.
 */
function drawClip<Image extends Size>(
  context: FrameContext<Image>,
  size: Size,
  item: FrameItem,
  clip: FrameClip,
  layer: FrameLayer,
  clips: ClipSources<Image>,
): boolean {
  const source = clips.frame(layer.index, clipSourceFrame(clip, item.durationFrames, layer.frame, clips.fps));
  const backdrop = clip.backdrop ? clips.backdrop(layer.index) : null;
  const zoom = (rect: Rect) => zoomRect(rect, size, layer.zoom);
  const region = clipRegionRect(size, clip.region);
  context.globalAlpha = layer.opacity;
  const shown = source ? intersect(placeClip(region, source, clip.fit, clip.focus), region) : region;
  if (backdrop) {
    const rect = zoom(placeImage(size, backdrop, "static", 0));
    const hole = zoom(shown);
    context.save();
    context.beginPath();
    context.rect(rect.x, rect.y, rect.width, rect.height);
    context.rect(hole.x, hole.y, hole.width, hole.height);
    context.clip("evenodd");
    context.drawImage(backdrop, rect.x, rect.y, rect.width, rect.height);
    context.restore();
  }
  if (source) {
    const area = zoom(region);
    const rect = zoom(placeClip(region, source, clip.fit, clip.focus));
    context.save();
    context.beginPath();
    context.rect(area.x, area.y, area.width, area.height);
    context.clip();
    context.drawImage(source, rect.x, rect.y, rect.width, rect.height);
    context.restore();
  }
  return Boolean(source) && (!clip.backdrop || Boolean(backdrop));
}

/** Indices of the items drawn at `frame` (the item and, during a transition, the one before it). */
export function itemsAt(timeline: readonly FrameItem[], frame: number): number[] {
  return timelineFrame(timeline, frame).layers.map((layer) => layer.index);
}

function clamp01(value: number): number {
  return Math.min(1, Math.max(0, value));
}
