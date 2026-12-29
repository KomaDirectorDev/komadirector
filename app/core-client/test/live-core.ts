/** Start a real core (`python -m komadirector serve`) for tests, with an isolated config folder. */
import { type ChildProcess, spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

import { imageSize } from "image-size";
import { PNG } from "pngjs";

import type { CoreEndpoint } from "../src/index.ts";

const coreDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..", "core");

/** The core's Python from the environment or the checkout's virtual environment. */
export function corePython(): string {
  const override = process.env.KOMADIRECTOR_CORE_PYTHON;
  if (override) return override;
  const candidates = [join(coreDir, ".venv", "Scripts", "python.exe"), join(coreDir, ".venv", "bin", "python")];
  const found = candidates.find((p) => existsSync(p));
  if (!found) {
    throw new Error(`no core virtual environment in ${coreDir}: run \`uv sync\` there`);
  }
  return found;
}

export interface LiveCore {
  endpoint: CoreEndpoint;
  workDir: string;
  stop(): Promise<void>;
}

export async function startCore(): Promise<LiveCore> {
  const workDir = await mkdtemp(join(tmpdir(), "komadirector-client-"));
  const token = randomBytes(24).toString("base64url");
  const child: ChildProcess = spawn(corePython(), ["-m", "komadirector", "serve", "--port", "0"], {
    cwd: coreDir,
    env: { ...process.env, KOMADIRECTOR_TOKEN: token, KOMADIRECTOR_CONFIG_DIR: join(workDir, "config") },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true, // never open a console window (tests must not take focus)
  });
  const stderr: string[] = [];
  child.stderr?.on("data", (chunk: Buffer) => stderr.push(chunk.toString()));
  const port = await new Promise<number>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`core did not start: ${stderr.join("")}`)), 30_000);
    child.once("exit", (code) => reject(new Error(`core exited (${code}): ${stderr.join("")}`)));
    createInterface({ input: child.stdout! }).on("line", (line) => {
      const message = JSON.parse(line) as { event?: string; port?: number };
      if (message.event === "ready" && typeof message.port === "number") {
        clearTimeout(timer);
        resolve(message.port);
      }
    });
  });
  return {
    endpoint: { baseUrl: `http://127.0.0.1:${port}`, token },
    workDir,
    async stop() {
      const exited = new Promise((resolve) => child.once("exit", resolve));
      child.kill();
      await exited;
      await rm(workDir, { recursive: true, force: true, maxRetries: 5 });
    },
  };
}

/** A solid-colour PNG. */
export function png(width: number, height: number, rgb: [number, number, number]): Buffer {
  const image = new PNG({ width, height });
  for (let i = 0; i < width * height; i++) {
    image.data.set([...rgb, 255], i * 4);
  }
  return PNG.sync.write(image);
}

/** Width and height of an image in any format the core serves. */
export function sizeOf(bytes: Uint8Array): [number, number] {
  const { width, height } = imageSize(bytes);
  return [width, height];
}
