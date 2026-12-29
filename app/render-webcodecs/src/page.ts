// The render page: draws each timeline frame with the shared drawing code, converts it to I420
// BT.709 and encodes it with WebCodecs through Mediabunny, which writes MP4 or WebM back to the
// main process. Runs in a hidden, sandboxed window of the runtime's own Electron process.
// Clips (render timeline v2) are decoded here: GIF and WebP with ImageDecoder, MP4 and WebM
// with Mediabunny's decoder (WebCodecs), one frame at a time.
import { clipFramesAt, contiguous, drawTimelineFrame, itemsAt, totalFrames, type FrameItem } from "@komadirector/timeline-frame";
import {
  ALL_FORMATS,
  BlobSource,
  Input,
  Mp4OutputFormat,
  Output,
  StreamTarget,
  type StreamTargetChunk,
  VideoSample,
  VideoSampleSink,
  VideoSampleSource,
  WebMOutputFormat,
  canEncodeVideo,
} from "mediabunny";
import { CLIP_TYPES, type Codec, type Encoders, type PageClip, type PageConfig, type PageItem, type RenderBridge } from "./protocol.ts";
import { BT709_LIMITED, i420Size, rgbaToI420 } from "./yuv.ts";

declare const MEDIABUNNY_VERSION: string;
declare global {
  interface Window {
    komaDirectorRender: RenderBridge;
  }
}

/** Bytes gathered before one write to the main process. */
const WRITE_CHUNK = 4 * 1024 * 1024;
/** Progress messages at most this often. */
const PROGRESS_MS = 100;

class Cancelled extends Error {}

async function fetchBlob(url: string, what: string): Promise<Blob> {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`cannot read ${what}: ${await response.text()}`);
  return response.blob();
}

async function decodeImage(url: string, what: string): Promise<ImageBitmap> {
  const blob = await fetchBlob(url, what);
  try {
    return await createImageBitmap(blob);
  } catch (e) {
    throw new Error(`cannot decode ${what}: ${String(e)}`, { cause: e });
  }
}

/** One clip's frames, decoded on request. Holds the last frame it returned (closed by the next one or `close`). */
interface ClipReader {
  frame(index: number): Promise<ImageBitmap>;
  close(): void;
}

function frameCountError(what: string, found: number, expected: number): Error {
  return new Error(`${what} has ${found} frames, the timeline says ${expected}`);
}

/** GIF and WebP: ImageDecoder gives each frame composited, by index. */
async function openImageClip(clip: PageClip, what: string): Promise<ClipReader> {
  const mime = CLIP_TYPES[clip.type];
  if (!(await ImageDecoder.isTypeSupported(mime))) throw new Error(`this runtime cannot decode ${mime} (${what})`);
  const data = await (await fetchBlob(clip.url, what)).arrayBuffer();
  const decoder = new ImageDecoder({ data, type: mime });
  let current: { index: number; bitmap: ImageBitmap } | null = null;
  try {
    // The track list is ready first; the frame count is final once all data is parsed.
    await decoder.tracks.ready;
    await decoder.completed;
    const found = decoder.tracks.selectedTrack?.frameCount ?? 0;
    if (found !== clip.frames) throw frameCountError(what, found, clip.frames);
  } catch (e) {
    decoder.close();
    throw e instanceof Error && e.message.startsWith(what) ? e : new Error(`cannot decode ${what}: ${String(e)}`, { cause: e });
  }
  return {
    async frame(index) {
      if (current?.index === index) return current.bitmap;
      const { image } = await decoder.decode({ frameIndex: index, completeFramesOnly: true });
      let bitmap: ImageBitmap;
      try {
        bitmap = await createImageBitmap(image);
      } finally {
        image.close();
      }
      current?.bitmap.close();
      current = { index, bitmap };
      return bitmap;
    },
    close() {
      current?.bitmap.close();
      current = null;
      decoder.close();
    },
  };
}

/**
 * MP4 and WebM: Mediabunny demuxes and decodes with WebCodecs, in presentation order. The render asks
 * for frames in order (or the same one again), so the reader walks forward through one iterator and
 * starts over only for an earlier frame.
 */
async function openVideoClip(clip: PageClip, what: string): Promise<ClipReader> {
  const input = new Input({ source: new BlobSource(await fetchBlob(clip.url, what)), formats: ALL_FORMATS });
  let samples: AsyncGenerator<VideoSample, void, unknown> | null = null;
  let position = -1;
  let current: ImageBitmap | null = null;
  try {
    const track = await input.getPrimaryVideoTrack();
    if (!track) throw new Error(`${what} has no video track`);
    if (!(await track.canDecode())) throw new Error(`this runtime cannot decode the ${String(track.codec)} video of ${what}`);
    const found = (await track.computePacketStats()).packetCount;
    if (found !== clip.frames) throw frameCountError(what, found, clip.frames);
    const sink = new VideoSampleSink(track);
    const stop = async () => {
      await samples?.return(undefined);
      samples = null;
      position = -1;
    };
    return {
      async frame(index) {
        if (position === index && current) return current;
        if (index < position) await stop();
        samples ??= sink.samples();
        let sample: VideoSample | null = null;
        while (position < index) {
          sample?.close();
          const next = await samples.next();
          if (next.done) throw frameCountError(what, position + 1, clip.frames);
          sample = next.value;
          position++;
        }
        try {
          const frame = sample!.toVideoFrame();
          try {
            current?.close();
            current = await createImageBitmap(frame);
          } finally {
            frame.close();
          }
        } finally {
          sample!.close();
        }
        return current;
      },
      close() {
        current?.close();
        current = null;
        void stop().finally(() => input.dispose());
      },
    };
  } catch (e) {
    input.dispose();
    throw e instanceof Error && (e.message.includes(what)) ? e : new Error(`cannot decode ${what}: ${String(e)}`, { cause: e });
  }
}

/** What an item needs on screen: an image, or a clip reader and its backdrop. */
interface Loaded {
  image?: ImageBitmap;
  clip?: ClipReader;
  backdrop?: ImageBitmap;
}

async function loadItem(item: PageItem, index: number, clipNumber: number): Promise<Loaded> {
  if (!item.clip) return { image: await decodeImage(item.url, `timeline image ${index + 1}`) };
  const what = `timeline clip ${clipNumber} (item ${index + 1})`;
  const backdrop = item.clip.backdropUrl ? await decodeImage(item.clip.backdropUrl, `the backdrop of ${what}`) : undefined;
  try {
    const open = item.clip.type === "gif" || item.clip.type === "webp" ? openImageClip : openVideoClip;
    return { clip: await open(item.clip, what), ...(backdrop ? { backdrop } : {}) };
  } catch (e) {
    backdrop?.close();
    throw e;
  }
}

function release(loaded: Loaded): void {
  loaded.image?.close();
  loaded.backdrop?.close();
  loaded.clip?.close();
}

/** Decoded images and open clips for the items around the frame being drawn; earlier ones are released. */
class Sources {
  private readonly loaded = new Map<number, Loaded>();
  private readonly pending = new Map<number, Promise<Loaded>>();
  private readonly items: readonly PageItem[];
  /** 1-based number of each clip among the clips, for messages. */
  private readonly clipNumbers: number[];
  private closed = false;

  constructor(items: readonly PageItem[]) {
    this.items = items;
    let clips = 0;
    this.clipNumbers = items.map((item) => (item.clip ? ++clips : 0));
  }

  image(index: number): ImageBitmap | undefined {
    return this.loaded.get(index)?.image;
  }

  backdrop(index: number): ImageBitmap | undefined {
    return this.loaded.get(index)?.backdrop;
  }

  /** The decoded clip frames for one output frame, by item index and clip frame. */
  async clipFrames(wanted: readonly { index: number; sourceFrame: number }[]): Promise<Map<string, ImageBitmap>> {
    const frames = new Map<string, ImageBitmap>();
    for (const { index, sourceFrame } of wanted) {
      const reader = this.loaded.get(index)?.clip;
      if (reader) frames.set(`${index}:${sourceFrame}`, await reader.frame(sourceFrame));
    }
    return frames;
  }

  /** Loads `indices`, starts loading `next` and releases everything before the first index. */
  async prepare(indices: readonly number[], next: number): Promise<void> {
    const first = Math.min(...indices);
    for (const [index, loaded] of this.loaded) {
      if (index < first) {
        release(loaded);
        this.loaded.delete(index);
      }
    }
    if (next < this.items.length) void this.load(next).catch(() => undefined); // reported when needed
    await Promise.all(indices.map((index) => this.load(index)));
  }

  private load(index: number): Promise<Loaded> {
    const done = this.loaded.get(index);
    if (done) return Promise.resolve(done);
    let pending = this.pending.get(index);
    if (!pending) {
      pending = loadItem(this.items[index]!, index, this.clipNumbers[index]!);
      this.pending.set(index, pending);
      pending.then(
        (loaded) => {
          this.pending.delete(index);
          if (this.closed) release(loaded);
          else this.loaded.set(index, loaded);
        },
        () => this.pending.delete(index),
      );
    }
    return pending;
  }

  close(): void {
    this.closed = true;
    for (const loaded of this.loaded.values()) release(loaded);
    this.loaded.clear();
  }
}

async function render(bridge: RenderBridge, config: PageConfig, cancelled: () => boolean): Promise<void> {
  const { width, height, fps } = config;
  const timeline: FrameItem[] = contiguous(
    config.items.map((item) => ({
      durationFrames: item.durationFrames,
      timeFrames: 0,
      motion: item.motion,
      transition: item.transition,
      focus: item.focus,
      clip: item.clip && {
        frames: item.clip.frames,
        fps: item.clip.fps,
        fit: item.clip.fit,
        focus: item.clip.focus,
        region: item.clip.region,
        retime: item.clip.retime,
        backdrop: item.clip.backdropUrl !== null,
      },
    })),
  );
  const frames = totalFrames(timeline);
  const container = config.codec === "avc" ? "mp4" : "webm";
  const encoding = {
    codec: config.codec,
    bitrate: config.bitrate,
    keyFrameInterval: config.keyFrameIntervalSec,
    hardwareAcceleration: config.hardwareAcceleration,
    latencyMode: "quality",
  } as const;
  if (!(await canEncodeVideo(config.codec, { width, height, bitrate: config.bitrate, hardwareAcceleration: config.hardwareAcceleration }))) {
    throw new Error(`this runtime cannot encode ${config.codec} at ${width}x${height} (${config.hardwareAcceleration})`);
  }

  let codecString = "";
  const source = new VideoSampleSource({
    ...encoding,
    onEncodedPacket: (_packet, meta) => {
      if (meta?.decoderConfig) codecString = meta.decoderConfig.codec;
    },
  });
  const target = new StreamTarget(
    new WritableStream<StreamTargetChunk>({ write: (chunk) => bridge.write(chunk.position, chunk.data) }),
    { chunked: true, chunkSize: WRITE_CHUNK },
  );
  const output = new Output({
    // `reserve`: the index goes at the front (plays while downloading) without keeping the file in memory.
    format: container === "mp4" ? new Mp4OutputFormat({ fastStart: "reserve" }) : new WebMOutputFormat(),
    target,
  });
  // No wall-clock time in the file, so a software H.264 render repeats byte for byte on one machine.
  output.setMetadataTags({ creationTime: null });
  output.addVideoTrack(source, { frameRate: fps, maximumPacketCount: frames });

  const canvas = new OffscreenCanvas(width, height);
  // willReadFrequently keeps the canvas in CPU memory: drawn and read back the same on every GPU.
  const context = canvas.getContext("2d", { alpha: false, willReadFrequently: true });
  if (!context) throw new Error("no 2D canvas context");
  // drawTimelineFrame sets the scaling filter, the same as the on-screen preview's.
  const sources = new Sources(config.items);
  const yuv = new Uint8Array(i420Size(width, height));

  await output.start();
  let lastProgress = 0;
  try {
    for (let frame = 0; frame < frames; frame++) {
      if (cancelled()) throw new Cancelled();
      const needed = itemsAt(timeline, frame);
      await sources.prepare(needed, Math.max(...needed) + 1);
      const clipFrames = await sources.clipFrames(clipFramesAt(timeline, frame, fps));
      const drawn = drawTimelineFrame<ImageBitmap>(context, { width, height }, timeline, frame, (index) => sources.image(index), {
        fps,
        frame: (index, sourceFrame) => clipFrames.get(`${index}:${sourceFrame}`),
        backdrop: (index) => sources.backdrop(index),
      });
      if (!drawn) throw new Error(`frame ${frame}: an image or clip frame was not loaded`);
      rgbaToI420(context.getImageData(0, 0, width, height).data, width, height, yuv);
      // Timestamps in whole microseconds from the frame number: no drift, the same in every run.
      const timestamp = Math.round((frame * 1_000_000) / fps);
      const videoFrame = new VideoFrame(yuv, {
        format: "I420",
        codedWidth: width,
        codedHeight: height,
        timestamp,
        duration: Math.round(((frame + 1) * 1_000_000) / fps) - timestamp,
        colorSpace: BT709_LIMITED,
      });
      const sample = new VideoSample(videoFrame);
      try {
        await source.add(sample);
      } finally {
        sample.close();
        videoFrame.close();
      }
      const now = performance.now();
      if (now - lastProgress >= PROGRESS_MS || frame === frames - 1) {
        lastProgress = now;
        bridge.progress(frame + 1);
      }
    }
    await output.finalize();
  } catch (e) {
    await output.cancel().catch(() => undefined);
    throw e;
  } finally {
    sources.close();
  }
  bridge.done({ codec: codecString, container, frames, mediabunnyVersion: MEDIABUNNY_VERSION });
}

/** Which codecs encode in software at the default export size (the plugin's health check). */
async function probe(): Promise<Encoders> {
  const check = (codec: Codec) =>
    canEncodeVideo(codec, { width: 1080, height: 1920, bitrate: 8_000_000, hardwareAcceleration: "prefer-software" }).catch(() => false);
  const [avc, vp9] = await Promise.all([check("avc"), check("vp9")]);
  return { avc, vp9 };
}

async function main(): Promise<void> {
  const bridge = window.komaDirectorRender;
  let stop = false;
  bridge.onCancel(() => (stop = true));
  try {
    const setup = await bridge.setup();
    if (setup.kind === "probe") bridge.probed(await probe());
    else await render(bridge, setup.config, () => stop);
  } catch (e) {
    bridge.fail(e instanceof Cancelled ? "cancelled" : e instanceof Error ? e.message : String(e));
  }
}

void main();
