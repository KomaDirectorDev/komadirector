/**
 * What the `render.webcodecs` plugin (Python) and this Electron runtime exchange.
 *
 * The plugin starts `electron dist/main.cjs --request <request.json> --profile <dir>` and reads
 * JSON lines on stdout (`RenderEvent`). `--profile` names an empty folder the runtime uses as its
 * Chromium profile (the plugin removes it afterwards; without it the runtime makes and removes a
 * temporary one). `electron dist/main.cjs --probe --profile <dir>` prints one `probe` event: the
 * versions and which codecs this runtime can encode, without rendering. Creating the request's `cancelFile` stops the render (Electron's main
 * process cannot read a piped stdin on Windows). Exit code 0: done, 2: cancelled, anything else:
 * failed. Inside the runtime, the page gets a `PageConfig` from the main
 * process and sends encoded bytes back to it (`RenderBridge`); images, clips and backdrops reach the
 * page only through the runtime's own `komadirector-render://` scheme, by index.
 */

export const REQUEST_VERSION = 1;

export type Codec = "avc" | "vp9";
export type HardwareAcceleration = "prefer-software" | "prefer-hardware";

/** `--request` file, written by the plugin. Paths are absolute. */
export interface RenderRequest {
  version: typeof REQUEST_VERSION;
  /**
   * A render timeline JSON file: format v1 (`RenderTimeline`: `items[]` of `image`, `duration_frames`,
   * `motion`, `transition`, optional `focus`) or v2 (`RenderTimelineV2`: `version: 2`, `items[]` typed `image` or
   * `clip`). Read by `readTimeline` in main.ts.
   */
  timeline: string;
  /** The video file to write; written as `<output>.part` and renamed when complete. */
  output: string;
  width: number;
  height: number;
  fps: number;
  codec: Codec;
  hardwareAcceleration: HardwareAcceleration;
  /** Target bitrate in bits per second. */
  bitrate: number;
  keyFrameIntervalSec: number;
  /** When this file appears, the render stops and the partial output is removed. */
  cancelFile?: string;
}

/** Clip file types the runtime decodes (`CLIP_CAPABILITIES` in the core): GIF and WebP with ImageDecoder, MP4 and WebM with Mediabunny. */
export const CLIP_TYPES = { gif: "image/gif", webp: "image/webp", mp4: "video/mp4", webm: "video/webm" } as const;
export type ClipType = keyof typeof CLIP_TYPES;

/** A video clip and its expected frame count for the render page. */
export interface PageClip {
  type: ClipType;
  /** `komadirector-render://render/clip/<index>` */
  url: string;
  /** Frames the timeline says the clip has; a clip that decodes to another count fails the render. */
  frames: number;
  fps: number;
  fit: "contain" | "cover";
  focus: [number, number] | null;
  region: { x: number; y: number; width: number; height: number } | null;
  retime: "stretch" | "hold";
  /** `komadirector-render://render/backdrop/<index>`, or null for black. */
  backdropUrl: string | null;
}

/** One image or clip on the render page timeline. */
export interface PageItem {
  /** `komadirector-render://render/image/<index>`; empty for a clip item. */
  url: string;
  durationFrames: number;
  motion: string;
  transition: string;
  focus: [number, number] | null;
  /** Set for a clip item (timeline v2): the clip is drawn instead of an image. */
  clip: PageClip | null;
}

export interface PageConfig {
  items: PageItem[];
  width: number;
  height: number;
  fps: number;
  codec: Codec;
  hardwareAcceleration: HardwareAcceleration;
  bitrate: number;
  keyFrameIntervalSec: number;
}

/** What the page gets from the main process: a render, or a probe of the encoders. */
export type PageSetup = { kind: "render"; config: PageConfig } | { kind: "probe" };

/** Whether the runtime can encode each codec in software at 1080x1920 (the probe). */
export type Encoders = Record<Codec, boolean>;

/** What the page reports when the file is complete. */
export interface PageResult {
  /** The codec string of the encoded stream, e.g. `avc1.640028`. */
  codec: string;
  container: "mp4" | "webm";
  frames: number;
  mediabunnyVersion: string;
}

export type RenderEvent =
  | { event: "started"; electronVersion: string; chromeVersion: string; frames: number }
  | { event: "progress"; frame: number; frames: number }
  | ({
      event: "done";
      output: string;
      bytes: number;
      encoder: "webcodecs";
      hardwareAcceleration: HardwareAcceleration;
      electronVersion: string;
      chromeVersion: string;
      width: number;
      height: number;
      fps: number;
      colorSpace: "bt709-limited";
    } & PageResult)
  | { event: "probe"; electronVersion: string; chromeVersion: string; mediabunnyVersion: string; encoders: Encoders }
  | { event: "cancelled" }
  | { event: "error"; message: string };

/** The page's view of the preload (`window.komaDirectorRender`). */
export interface RenderBridge {
  setup(): Promise<PageSetup>;
  write(position: number, data: Uint8Array): Promise<void>;
  progress(frame: number): void;
  done(result: PageResult): void;
  probed(encoders: Encoders): void;
  fail(message: string): void;
  /** Called once when the plugin asks to stop. */
  onCancel(listener: () => void): void;
}

export const CHANNEL = {
  config: "render:config",
  write: "render:write",
  progress: "render:progress",
  done: "render:done",
  probed: "render:probed",
  fail: "render:fail",
  cancel: "render:cancel",
} as const;
