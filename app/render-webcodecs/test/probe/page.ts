// Test tool page: see main.ts. Runs with Node integration (a local test file, never product code).
import { ALL_FORMATS, BufferSource, Input, VideoSampleSink } from "mediabunny";

declare const require: (name: string) => unknown;
const { readFileSync } = require("node:fs") as typeof import("node:fs");
const { ipcRenderer } = require("electron") as typeof import("electron");

/** Mean colour of each grid cell, row by row, per frame. */
export type Probe = { width: number; height: number; frames: [number, number, number][][] } | { error: string };

async function probe(): Promise<Probe> {
  const query = new URLSearchParams(location.search);
  const columns = Number(query.get("columns"));
  const rows = Number(query.get("rows"));
  const data = readFileSync(query.get("video")!);
  const input = new Input({ source: new BufferSource(data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength)), formats: ALL_FORMATS });
  const track = await input.getPrimaryVideoTrack();
  if (!track) return { error: "no video track" };
  const width = track.displayWidth;
  const height = track.displayHeight;
  const canvas = new OffscreenCanvas(width, height);
  const context = canvas.getContext("2d", { willReadFrequently: true })!;
  const frames: [number, number, number][][] = [];
  for await (const sample of new VideoSampleSink(track).samples()) {
    const frame = sample.toVideoFrame();
    context.drawImage(frame, 0, 0, width, height);
    frame.close();
    sample.close();
    const pixels = context.getImageData(0, 0, width, height).data;
    const cells: [number, number, number][] = [];
    for (let row = 0; row < rows; row++) {
      for (let column = 0; column < columns; column++) {
        const x0 = Math.floor((column * width) / columns);
        const x1 = Math.floor(((column + 1) * width) / columns);
        const y0 = Math.floor((row * height) / rows);
        const y1 = Math.floor(((row + 1) * height) / rows);
        const sum = [0, 0, 0];
        for (let y = y0; y < y1; y++) {
          for (let x = x0; x < x1; x++) {
            const i = (y * width + x) * 4;
            sum[0]! += pixels[i]!;
            sum[1]! += pixels[i + 1]!;
            sum[2]! += pixels[i + 2]!;
          }
        }
        const n = (x1 - x0) * (y1 - y0);
        cells.push([Math.round(sum[0]! / n), Math.round(sum[1]! / n), Math.round(sum[2]! / n)]);
      }
    }
    frames.push(cells);
  }
  input.dispose();
  return { width, height, frames };
}

probe().then(
  (result) => ipcRenderer.send("probe:done", result),
  (e: unknown) => ipcRenderer.send("probe:done", { error: String(e) }),
);
