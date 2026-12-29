import { call } from "@komadirector/core-client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { coreKey } from "../../core/coreLaunch.ts";
import { type InOpening, inOpening, keys, useShownOpening } from "../../core/queries.ts";
import { thumbDeviceWidth } from "../arrange/grid.ts";
import { type FlipbookFps, type FlipbookFrame, type PairNote } from "./flipbook-model.ts";
import "./flipbook.css";

const NOTES: readonly PairNote[] = ["ok", "boils", "drifts"];

interface FrameDecode {
  abort: AbortController;
  decoded: Promise<ImageBitmap | null>;
}

/** Reuses one canvas and decodes only the current frame and the next two frames. */
export function Flipbook({ frames, folder }: { frames: FlipbookFrame[]; folder: string }) {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const opening = useShownOpening(); // a note is saved to the opening it was clicked in
  const [fps, setFps] = useState<FlipbookFps>(8);
  const [playing, setPlaying] = useState(false);
  const [displayed, setDisplayed] = useState<{ index: number; id: string | null } | null>(null);
  const [seekRevision, setSeekRevision] = useState(0);
  const canvas = useRef<HTMLCanvasElement>(null);
  const cursor = useRef(0);
  // A note-only save does not restart the playback clock.
  const sequence = useMemo(
    () => JSON.stringify(frames.map(({ id, source, ticks }) => ({ id, source, ticks }))),
    [frames],
  );
  const note = useMutation({
    mutationFn: ({ after, before, value, opening: origin }: InOpening<{ after: string; before: string; value: PairNote | null }>) =>
      call(client.api.PUT("/gaps/{after}/{before}/pair-note", {
        params: { path: { after, before } },
        body: { note: value, projectFolder: folder },
        ...inOpening(origin),
      })),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.project(coreKey(client)) }),
  });

  useEffect(() => {
    const playback = JSON.parse(sequence) as Pick<FlipbookFrame, "id" | "source" | "ticks">[];
    const surface = canvas.current;
    const context = surface?.getContext("2d");
    if (!surface || !context || !playback.length) return;
    const limit = Math.min(512, thumbDeviceWidth(surface.clientWidth, window.devicePixelRatio || 1));
    const images = new Map<number, FrameDecode>();
    let active = true;
    let timer: number | undefined;

    function release({ abort, decoded }: FrameDecode) {
      abort.abort();
      void decoded.then((image) => image?.close());
    }

    function preload(index: number) {
      const existing = images.get(index);
      if (existing) return existing;
      const { source } = playback[index]!;
      const url = source.kind === "cut"
        ? client.imageUrl(source.cutId, limit, { derived: Boolean(source.derived) })
        : client.fileUrl(source.relPath, limit);
      const abort = new AbortController();
      const decoded = fetch(url, { signal: abort.signal })
        .then((response) => {
          if (!response.ok) throw new Error("Image request failed");
          return response.blob();
        })
        .then((blob) => createImageBitmap(blob))
        .catch(() => null);
      const entry = { abort, decoded };
      images.set(index, entry);
      return entry;
    }

    const show = async (position: number, deadline?: number) => {
      const next = (position + 1) % playback.length;
      const wanted = new Set(playing ? [position, next, (next + 1) % playback.length] : [position]);
      for (const [i, entry] of images) {
        if (wanted.has(i)) continue;
        release(entry);
        images.delete(i);
      }
      const { decoded } = preload(position);
      for (const i of wanted) preload(i);
      const image = await decoded;
      if (!active) return;
      cursor.current = position;
      const frame = playback[position]!;
      if (!image) {
        context.clearRect(0, 0, surface.width, surface.height);
        setDisplayed({ index: position, id: null });
        setPlaying(false);
        return;
      }
      const scale = Math.min(surface.width / image.width, surface.height / image.height);
      const width = image.width * scale;
      const height = image.height * scale;
      context.clearRect(0, 0, surface.width, surface.height);
      context.drawImage(image, (surface.width - width) / 2, (surface.height - height) / 2, width, height);
      setDisplayed({ index: position, id: frame.id });
      if (playing) {
        const now = performance.now();
        const period = frame.ticks * 1000 / fps;
        const nextAt = Math.max(now + period / 2, (deadline ?? now) + period);
        timer = window.setTimeout(() => void show(next, nextAt), nextAt - now);
      }
    };
    void show(Math.min(cursor.current, playback.length - 1));
    return () => {
      active = false;
      window.clearTimeout(timer);
      for (const entry of images.values()) release(entry);
    };
  }, [client, fps, playing, seekRevision, sequence]);

  const index = Math.min(displayed?.index ?? 0, frames.length - 1);
  const frame = frames[index];
  const transition = frame?.transition;
  const seek = (position: number) => {
    setPlaying(false);
    cursor.current = position;
    setSeekRevision((revision) => revision + 1);
  };

  if (!frame) return <p className="muted">No playable keys in this sequence.</p>;

  return (
    <>
      <canvas ref={canvas} className="flipbook-stage" width={512} height={512}
        aria-label="Flipbook preview" data-frame={displayed?.id ?? undefined} />
      <div className="flipbook-controls">
        <button type="button" onClick={() => setPlaying(!playing)}>{playing ? "Pause" : "Play"}</button>
        <label>
          Playback speed{" "}
          <select value={fps} onChange={(event) => setFps(event.target.value === "12" ? 12 : 8)}>
            <option value={8}>8 fps</option>
            <option value={12}>12 fps</option>
          </select>
        </label>
        <button type="button" aria-label="Previous key" disabled={index === 0}
          onClick={() => seek(index - 1)}>←</button>
        <button type="button" aria-label="Next key" disabled={index >= frames.length - 1}
          onClick={() => seek(index + 1)}>→</button>
        <span>{Math.min(index + 1, frames.length)} / {frames.length}</span>
      </div>
      {transition && (
        <label>
          Pair note · {frame.id} → {transition.before}{" "}
          <select aria-label="Pair note" value={transition.note ?? ""} disabled={playing || note.isPending}
            onChange={(event) => {
              const value = NOTES.find((item) => item === event.target.value) ?? null;
              note.mutate({ after: frame.id, before: transition.before, value, opening });
            }}>
            <option value="">Unmarked</option>
            {NOTES.map((item) => <option key={item} value={item}>{item}</option>)}
          </select>
        </label>
      )}
      {displayed?.id === null && <p role="alert" className="error banner">This key image could not be loaded.</p>}
      {note.error && <p role="alert" className="error banner">{note.error.message}</p>}
    </>
  );
}
