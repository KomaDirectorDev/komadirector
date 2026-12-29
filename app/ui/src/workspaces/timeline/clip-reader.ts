/**
 * Clip frames for the fast Timeline preview: a gap's clip decoded one frame at a time, as the
 * preview's playhead asks for them. GIF and WebP go through WebCodecs `ImageDecoder` where the
 * browser has it (only the first frame without it); MP4 and WebM through a hidden, muted `<video>`
 * that is seeked to each frame. Approximate, like the rest of the preview: while a frame decodes,
 * the last decoded one stands in, and during playback frames the decoder cannot keep up with are
 * skipped. `render.webcodecs` decodes every frame for the export.
 */

/** Decoded clip frames kept per clip, most recent last. */
const KEEP_FRAMES = 6;

export interface PreviewClip {
  /** The decoded frame `index`, or the nearest one decoded so far (`exact: false`), or null before any. */
  peek(index: number): { image: ImageBitmap; exact: boolean } | null;
  /** Asks for frame `index`; `onFrame` is called when it is ready. Only the latest request is kept. */
  request(index: number): void;
  close(): void;
}

interface Decoder {
  decode(index: number): Promise<ImageBitmap>;
  close(): void;
}

/** Whether a clip at `ref` decodes as an image sequence (GIF, WebP) rather than a video (MP4, WebM). */
export function isImageClip(ref: string): boolean {
  return /\.(gif|webp)$/i.test(ref);
}

/** A clip over `decoder`: keeps the last few frames, decodes one request at a time. */
export function previewClip(decoder: Decoder, onFrame: () => void): PreviewClip {
  const frames = new Map<number, ImageBitmap>();
  let wanted: number | null = null;
  let busy = false;
  let closed = false;

  const keep = (index: number, image: ImageBitmap) => {
    frames.delete(index);
    frames.set(index, image);
    while (frames.size > KEEP_FRAMES) {
      const [oldest, bitmap] = frames.entries().next().value!;
      bitmap.close();
      frames.delete(oldest);
    }
  };

  const run = async () => {
    busy = true;
    while (wanted !== null && !closed) {
      const index = wanted;
      wanted = null;
      if (frames.has(index)) continue;
      try {
        const image = await decoder.decode(index);
        if (closed) image.close();
        else keep(index, image);
      } catch {
        // A frame that does not decode stays on the nearest one.
        continue;
      }
      if (!closed) onFrame();
    }
    busy = false;
  };

  return {
    peek(index) {
      const exact = frames.get(index);
      if (exact) return { image: exact, exact: true };
      let nearest: [number, ImageBitmap] | null = null;
      for (const entry of frames) {
        if (!nearest || Math.abs(entry[0] - index) < Math.abs(nearest[0] - index)) nearest = entry;
      }
      return nearest ? { image: nearest[1], exact: false } : null;
    },
    request(index) {
      if (closed || frames.has(index)) return;
      wanted = index;
      if (!busy) void run();
    },
    close() {
      closed = true;
      for (const bitmap of frames.values()) bitmap.close();
      frames.clear();
      decoder.close();
    },
  };
}

/** GIF or WebP: ImageDecoder by frame index, or the first frame only where there is no ImageDecoder. */
async function imageDecoder(blob: Blob, type: string): Promise<Decoder> {
  if (typeof ImageDecoder === "undefined" || !(await ImageDecoder.isTypeSupported(type))) {
    const first = await createImageBitmap(blob);
    return {
      decode: () => createImageBitmap(first),
      close: () => first.close(),
    };
  }
  const decoder = new ImageDecoder({ data: await blob.arrayBuffer(), type });
  return {
    async decode(index) {
      await decoder.tracks.ready;
      const count = decoder.tracks.selectedTrack?.frameCount ?? 1;
      const { image } = await decoder.decode({ frameIndex: Math.min(index, Math.max(0, count - 1)) });
      try {
        return await createImageBitmap(image);
      } finally {
        image.close();
      }
    },
    close: () => decoder.close(),
  };
}

/** MP4 or WebM: a muted video element seeked to the middle of each frame at the clip's `fps`. */
async function videoDecoder(blob: Blob, fps: number): Promise<Decoder> {
  const url = URL.createObjectURL(blob);
  const video = document.createElement("video");
  video.muted = true;
  video.preload = "auto";
  video.playsInline = true;
  const once = (event: string) =>
    new Promise<void>((resolve, reject) => {
      const done = () => {
        video.removeEventListener(event, done);
        video.removeEventListener("error", failed);
        resolve();
      };
      const failed = () => {
        video.removeEventListener(event, done);
        video.removeEventListener("error", failed);
        reject(new Error("the clip does not play here"));
      };
      video.addEventListener(event, done);
      video.addEventListener("error", failed);
    });
  const loaded = once("loadeddata");
  video.src = url;
  try {
    await loaded;
  } catch (e) {
    URL.revokeObjectURL(url);
    throw e;
  }
  return {
    async decode(index) {
      const time = Math.min((index + 0.5) / fps, Math.max(0, video.duration - 0.001));
      if (Math.abs(video.currentTime - time) > 1e-4) {
        const seeked = once("seeked");
        video.currentTime = time;
        await seeked;
      }
      return createImageBitmap(video);
    },
    close() {
      video.removeAttribute("src");
      video.load();
      URL.revokeObjectURL(url);
    },
  };
}

/** Fetches the clip at `url` and opens it for the preview. */
export async function openPreviewClip(
  url: string,
  ref: string,
  fps: number,
  signal: AbortSignal,
  onFrame: () => void,
): Promise<PreviewClip> {
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error("Clip request failed");
  const blob = await response.blob();
  const decoder = isImageClip(ref)
    ? await imageDecoder(blob, ref.toLowerCase().endsWith(".gif") ? "image/gif" : "image/webp")
    : await videoDecoder(blob, fps);
  if (signal.aborted) {
    decoder.close();
    throw new DOMException("aborted", "AbortError");
  }
  return previewClip(decoder, onFrame);
}
