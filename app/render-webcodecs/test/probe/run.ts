// Builds and runs the decoding probe (main.ts, page.ts) from the tests: decodes a video in a hidden
// Electron window and returns the mean colour of each grid cell per frame.
import { build } from "esbuild";
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { guardDialogs } from "../../../test/native-dialogs.ts";
import type { Rgb } from "../gif.ts";
import type { Probe } from "./page.ts";

const electron = createRequire(import.meta.url)("electron") as unknown as string;

/** Bundles the probe into `<dir>/probe/`. */
export async function buildProbe(dir: string): Promise<void> {
  const out = path.join(dir, "probe");
  await Promise.all([
    build({ bundle: true, platform: "node", format: "cjs", external: ["electron"], logLevel: "warning",
      entryPoints: [path.join(import.meta.dirname, "main.ts")], outfile: path.join(out, "main.cjs") }),
    build({ bundle: true, platform: "browser", format: "iife", target: "chrome130", external: ["electron", "node:fs"], logLevel: "warning",
      entryPoints: [path.join(import.meta.dirname, "page.ts")], outfile: path.join(out, "page.js") }),
  ]);
  writeFileSync(path.join(out, "probe.html"), '<!doctype html>\n<meta charset="utf-8">\n<script src="page.js"></script>\n');
}

/** Decodes `video` with the probe built in `dir`: per frame, the mean colour of `columns` x `rows` cells, row by row. */
export async function probe(dir: string, video: string, columns: number, rows: number): Promise<{ width: number; height: number; frames: Rgb[][] }> {
  const dialogs = await guardDialogs("probe");
  const env: NodeJS.ProcessEnv = { ...process.env, ...dialogs.env };
  delete env.ELECTRON_RUN_AS_NODE;
  const child = spawn(electron, [...(process.platform === "linux" ? ["--no-sandbox"] : []), ...dialogs.args, path.join(dir, "probe", "main.cjs"), video, String(columns), String(rows)], {
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
    env,
  });
  dialogs.watch(child);
  let stdout = "";
  let stderr = "";
  child.stdout.on("data", (chunk: Buffer) => (stdout += chunk.toString()));
  child.stderr.on("data", (chunk: Buffer) => (stderr += chunk.toString()));
  return new Promise((resolve, reject) =>
    child.on("close", (code) => {
      const line = stdout.split("\n").find((l) => l.startsWith("{"));
      if (code !== 0 || !line) return reject(new Error(`probe failed (${code}): ${stderr}`));
      const result = JSON.parse(line) as Probe;
      if ("error" in result) return reject(new Error(result.error));
      resolve(result);
    }),
  );
}

/** Whether two colours are within `tolerance` per channel (H.264 and 4:2:0 shift colours a little). */
export function near(actual: Rgb | undefined, expected: Rgb, tolerance = 40): boolean {
  return actual !== undefined && actual.every((value, i) => Math.abs(value - expected[i]!) <= tolerance);
}
