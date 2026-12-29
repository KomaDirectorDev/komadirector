// Electron main process of the render.webcodecs runtime. Not the app shell: the plugin starts
// this as its own process for one render and it exits when the file is written.
//
//   electron dist/main.cjs --request <request.json> [--profile <dir>] [--parent-pid <pid>]
//   electron dist/main.cjs --probe [--profile <dir>] [--parent-pid <pid>]
//
// The window is never shown and never focusable; nothing appears on screen or in the taskbar. In
// `prefer-software` mode the GPU is disabled as well, so drawing and encoding run on the CPU and
// H.264 gives the same bytes for the same input on the same machine and runtime. Protocol: src/protocol.ts.
import { BrowserWindow, type IpcMainEvent, type IpcMainInvokeEvent, app, ipcMain, net, protocol } from "electron";
import { closeSync, existsSync, mkdtempSync, openSync, readFileSync, renameSync, rmSync, statSync, writeSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import {
  CHANNEL,
  CLIP_TYPES,
  type ClipType,
  type PageClip,
  type PageItem,
  type PageResult,
  type PageSetup,
  REQUEST_VERSION,
  type RenderEvent,
  type RenderRequest,
} from "./protocol.ts";

const SCHEME = "komadirector-render";
const ORIGIN = `${SCHEME}://render`;
const PAGE_CSP = "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self'";

// Set up before anything below can fail: the handlers that follow may run at any time.
let fd: number | null = null;
let finished = false;
let exiting = false;
let cancelRequested = false;
let window: BrowserWindow | null = null;
let partPath = "";
/** The profile folder made here, to remove at exit; null when the plugin gave one. */
let ownProfile: string | null = null;

// This process shows nothing and has no user. Without this handler Electron reports an uncaught
// exception of the main process in a blocking error box, and the whole process tree stays until
// somebody clicks it away. Report it like any other failure and exit instead.
process.on("uncaughtException", (error) => {
  if (exiting) return;
  console.error("render runtime: uncaught exception;", error);
  // Thrown by finish() itself, which does not run twice: only the exit is left to do.
  if (finished) exit(1);
  else finish(1, { event: "error", message: `unexpected error: ${error.message}` });
});
// The plugin is the only reader of stdout. When it is gone (the app quit, the core crashed or closed the
// pipe), a write fails with EPIPE: nobody waits for the result, so stop. Attached with or without
// --parent-pid: an "error" event nobody handles is an uncaught exception.
process.stdout.on("error", (error) => {
  if (finished) return;
  console.error(`render runtime: stdout is closed (${error.message}); stopping`);
  finish(1, { event: "error", message: "stdout is closed" });
});
// Diagnostics only: losing them stops nothing, and there is nowhere left to report it.
process.stderr.on("error", () => {});

function emit(event: RenderEvent): void {
  process.stdout.write(`${JSON.stringify(event)}\n`);
}

function argument(name: string): string | undefined {
  const at = process.argv.indexOf(name);
  return at >= 0 ? process.argv[at + 1] : undefined;
}

/** A timeline item as the runtime plays it: an image, or (render timeline v2) a clip. */
type TimelineItem =
  | { kind: "image"; image: string; durationFrames: number; motion: string; transition: string; focus: PageItem["focus"] }
  | {
      kind: "clip";
      clip: string;
      type: ClipType;
      durationFrames: number;
      transition: string;
      frames: number;
      fps: number;
      fit: PageClip["fit"];
      focus: PageClip["focus"];
      region: PageClip["region"];
      retime: PageClip["retime"];
      backdrop: string | null;
    };

function readRequest(file: string): RenderRequest {
  const request = JSON.parse(readFileSync(file, "utf8")) as RenderRequest;
  if (request.version !== REQUEST_VERSION) throw new Error(`unsupported request version ${String(request.version)}`);
  for (const key of ["width", "height", "fps", "bitrate", "keyFrameIntervalSec"] as const) {
    if (!(typeof request[key] === "number" && request[key] > 0)) throw new Error(`request.${key} must be a positive number`);
  }
  if (request.width % 2 || request.height % 2) throw new Error("width and height must be even");
  if (request.codec !== "avc" && request.codec !== "vp9") throw new Error(`unsupported codec ${String(request.codec)}`);
  if (request.hardwareAcceleration !== "prefer-software" && request.hardwareAcceleration !== "prefer-hardware") {
    throw new Error(`unsupported hardwareAcceleration ${String(request.hardwareAcceleration)}`);
  }
  return request;
}

type Raw = Record<string, unknown>;

function isRecord(value: unknown): value is Raw {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function absolute(value: unknown, what: string): string {
  if (typeof value !== "string" || !path.isAbsolute(value)) throw new Error(`timeline ${what} paths must be absolute`);
  return value;
}

function positiveInteger(value: unknown, what: string): number {
  if (!Number.isInteger(value) || (value as number) < 1) throw new Error(`${what} must be >= 1`);
  return value as number;
}

function fraction(value: unknown): value is number {
  return typeof value === "number" && value >= 0 && value <= 1;
}

function readFocus(value: unknown, what: string): [number, number] | null {
  if (value == null) return null;
  if (Array.isArray(value) && value.length === 2 && fraction(value[0]) && fraction(value[1])) {
    return [value[0], value[1]];
  }
  throw new Error(`${what}: focus must be a pair of fractions`);
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[], fallback: T, what: string): T {
  if (value === undefined) return fallback;
  if (typeof value === "string" && (allowed as readonly string[]).includes(value)) return value as T;
  throw new Error(`unknown ${what} ${JSON.stringify(value)}`);
}

function readImage(item: Raw): TimelineItem {
  return {
    kind: "image",
    image: absolute(item.image, "image"),
    durationFrames: positiveInteger(item.duration_frames, "duration_frames"),
    motion: typeof item.motion === "string" ? item.motion : "static",
    transition: typeof item.transition === "string" ? item.transition : "cut",
    focus: readFocus(item.focus, "timeline image"),
  };
}

function readClip(item: Raw, n: number): TimelineItem {
  const clip = absolute(item.clip, "clip");
  const type = path.extname(clip).slice(1).toLowerCase();
  if (!Object.hasOwn(CLIP_TYPES, type)) throw new Error(`timeline clip ${n}: ${path.extname(clip) || "a file without a suffix"} is not a clip type`);
  const focus = readFocus(item.focus, `timeline clip ${n}`);
  const { region } = item;
  if (
    region != null &&
    !(
      isRecord(region) &&
      fraction(region.x) &&
      fraction(region.y) &&
      fraction(region.width) &&
      fraction(region.height) &&
      region.width > 0 &&
      region.height > 0 &&
      region.x + region.width <= 1 + 1e-9 &&
      region.y + region.height <= 1 + 1e-9
    )
  ) {
    throw new Error(`timeline clip ${n}: the region must lie inside the frame`);
  }
  return {
    kind: "clip",
    clip,
    type: type as ClipType,
    durationFrames: positiveInteger(item.duration_frames, "duration_frames"),
    transition: typeof item.transition === "string" ? item.transition : "cut",
    frames: positiveInteger(item.frames, `timeline clip ${n}: frames`),
    fps: positiveInteger(item.fps, `timeline clip ${n}: fps`),
    fit: oneOf(item.fit, ["contain", "cover"] as const, "contain", "fit"),
    focus,
    region: region == null ? null : { x: region.x as number, y: region.y as number, width: region.width as number, height: region.height as number },
    retime: oneOf(item.retime, ["stretch", "hold"] as const, "stretch", "retime"),
    backdrop: item.backdrop == null ? null : absolute(item.backdrop, "backdrop"),
  };
}

/**
 * Read a render timeline file of either format: one without `version` is v1 (images only), one with
 * `"version": 2` is v2 (typed `image` and `clip` items). Another version or an unknown item
 * type is an error, never skipped.
 */
function readTimeline(file: string): TimelineItem[] {
  const timeline = JSON.parse(readFileSync(file, "utf8")) as unknown;
  if (!isRecord(timeline)) throw new Error("the timeline is not a JSON object");
  const version = timeline.version;
  if (version !== undefined && version !== 2) throw new Error(`unknown render timeline version ${JSON.stringify(version)}`);
  if (!Array.isArray(timeline.items) || timeline.items.length === 0) throw new Error("the timeline has no items");
  let clips = 0;
  return timeline.items.map((item: unknown) => {
    if (!isRecord(item)) throw new Error("timeline items must be objects");
    if (version === undefined) return readImage(item);
    if (item.type === "image") return readImage(item);
    if (item.type === "clip") return readClip(item, ++clips);
    throw new Error(`unknown timeline item type ${JSON.stringify(item.type)}`);
  });
}

declare const MEDIABUNNY_VERSION: string;

const probing = process.argv.includes("--probe");
let request: RenderRequest | null = null;
let items: TimelineItem[] = [];
try {
  const file = argument("--request");
  if (!probing && !file) throw new Error("usage: electron main.cjs --request <request.json> [--profile <dir>] [--parent-pid <pid>] | --probe [--profile <dir>] [--parent-pid <pid>]");
  if (file) {
    request = readRequest(file);
    items = readTimeline(request.timeline);
  }
} catch (e) {
  emit({ event: "error", message: e instanceof Error ? e.message : String(e) });
  process.exit(1);
}

// A profile of its own, so this process never shares (or locks) the app's. The plugin passes a
// folder inside its temporary directory and removes it after the process exits; a profile made
// here is removed on exit as well as Windows allows.
const givenProfile = argument("--profile");
const profile = givenProfile ?? (ownProfile = mkdtempSync(path.join(tmpdir(), "komadirector-render-")));
app.setPath("userData", profile);
app.setPath("sessionData", profile);
if (probing || request?.hardwareAcceleration === "prefer-software") app.disableHardwareAcceleration();
// Keep working while hidden.
app.commandLine.appendSwitch("disable-renderer-backgrounding");
app.commandLine.appendSwitch("disable-background-timer-throttling");
app.commandLine.appendSwitch("disable-features", "CalculateNativeWinOcclusion");
app.dock?.hide();

protocol.registerSchemesAsPrivileged([
  { scheme: SCHEME, privileges: { standard: true, secure: true, supportFetchAPI: true } },
]);

if (request) partPath = `${request.output}.part`;

/** Ends the process and its Chromium child processes. */
function exit(code: number): void {
  exiting = true;
  app.exit(code);
}

function finish(code: number, event: RenderEvent): void {
  if (finished) return;
  finished = true;
  if (fd !== null) closeSync(fd);
  fd = null;
  if (code !== 0 && partPath) rmSync(partPath, { force: true });
  emit(event);
  window?.destroy();
  if (ownProfile !== null) {
    try {
      rmSync(ownProfile, { recursive: true, force: true, maxRetries: 3 });
    } catch {
      // Still in use on Windows; it is in the temp folder.
    }
  }
  exit(code);
}

function fail(message: string): void {
  if (cancelRequested && message === "cancelled") finish(2, { event: "cancelled" });
  else finish(1, { event: "error", message });
}

/** The file behind `/image/<i>`, `/clip/<i>` or `/backdrop/<i>`: only what the timeline names. */
function mediaFile(item: TimelineItem | undefined, kind: string): string | undefined {
  if (item?.kind === "image") return kind === "image" ? item.image : undefined;
  if (item?.kind === "clip") return kind === "clip" ? item.clip : kind === "backdrop" ? (item.backdrop ?? undefined) : undefined;
  return undefined;
}

function serve(): void {
  const dist = __dirname;
  const files: Record<string, string> = { "/page.html": "page.html", "/page.js": "page.js" };
  protocol.handle(SCHEME, async (req) => {
    const url = new URL(req.url);
    const media = /^\/(image|clip|backdrop)\/(\d+)$/.exec(url.pathname);
    let file: string | undefined;
    if (url.host !== "render") file = undefined;
    else if (media) file = mediaFile(items[Number(media[2])], media[1]!);
    else if (files[url.pathname]) file = path.join(dist, files[url.pathname]!);
    if (!file) return new Response("not found", { status: 404 });
    try {
      if (!statSync(file).isFile()) throw new Error("not a file");
    } catch {
      return new Response(`not found: ${file}`, { status: 404 });
    }
    const response = await net.fetch(pathToFileURL(file).toString());
    const headers = new Headers(response.headers);
    headers.set("Content-Security-Policy", PAGE_CSP);
    return new Response(response.body, { status: response.status, headers });
  });
}

function pageSetup(): PageSetup {
  if (!request) return { kind: "probe" };
  return {
    kind: "render",
    config: {
      items: items.map((item, index) =>
        item.kind === "image"
          ? {
              url: `${ORIGIN}/image/${index}`,
              durationFrames: item.durationFrames,
              motion: item.motion,
              transition: item.transition,
              focus: item.focus,
              clip: null,
            }
          : {
              url: "",
              durationFrames: item.durationFrames,
              motion: "static",
              transition: item.transition,
              focus: null,
              clip: {
                type: item.type,
                url: `${ORIGIN}/clip/${index}`,
                frames: item.frames,
                fps: item.fps,
                fit: item.fit,
                focus: item.focus,
                region: item.region,
                retime: item.retime,
                backdropUrl: item.backdrop === null ? null : `${ORIGIN}/backdrop/${index}`,
              },
            },
      ),
      width: request.width,
      height: request.height,
      fps: request.fps,
      codec: request.codec,
      hardwareAcceleration: request.hardwareAcceleration,
      bitrate: request.bitrate,
      keyFrameIntervalSec: request.keyFrameIntervalSec,
    },
  };
}

const frames = items.reduce((sum, item) => sum + item.durationFrames, 0);

/** Only the render page's own main frame may talk to this process. */
function fromPage(event: IpcMainEvent | IpcMainInvokeEvent): boolean {
  return window !== null && event.sender === window.webContents && event.senderFrame === window.webContents.mainFrame;
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function pageResult(value: unknown): PageResult {
  const result = (typeof value === "object" && value !== null ? value : {}) as Record<string, unknown>;
  const { codec, container, frames: count, mediabunnyVersion } = result;
  if (typeof codec !== "string" || typeof mediabunnyVersion !== "string") throw new Error("the page sent an invalid result");
  const expected = request?.codec === "avc" ? "mp4" : "webm";
  if (container !== expected) throw new Error(`unexpected container ${String(container)}`);
  if (count !== frames) throw new Error(`the page encoded ${String(count)} frames, expected ${frames}`);
  return { codec, container: expected, frames, mediabunnyVersion };
}

ipcMain.handle(CHANNEL.config, (event) => {
  if (!fromPage(event)) throw new Error("not the render page");
  return pageSetup();
});
ipcMain.handle(CHANNEL.write, (event, position: unknown, data: unknown) => {
  if (!fromPage(event) || !request) throw new Error("not the render page");
  if (!isCount(position) || !(data instanceof Uint8Array)) throw new Error("invalid write");
  fd ??= openSync(partPath, "w");
  writeSync(fd, data, 0, data.byteLength, position);
});
ipcMain.on(CHANNEL.progress, (event, frame: unknown) => {
  if (fromPage(event) && isCount(frame)) emit({ event: "progress", frame, frames });
});
ipcMain.on(CHANNEL.fail, (event, message: unknown) => {
  if (fromPage(event)) fail(typeof message === "string" ? message : "the render page failed");
});
ipcMain.on(CHANNEL.probed, (event, encoders: unknown) => {
  if (!fromPage(event) || request) return;
  const found = (typeof encoders === "object" && encoders !== null ? encoders : {}) as Record<string, unknown>;
  finish(0, {
    event: "probe",
    electronVersion: process.versions.electron,
    chromeVersion: process.versions.chrome,
    mediabunnyVersion: MEDIABUNNY_VERSION,
    encoders: { avc: found["avc"] === true, vp9: found["vp9"] === true },
  });
});
ipcMain.on(CHANNEL.done, (event, value: unknown) => {
  if (!fromPage(event) || !request) return;
  try {
    // Only known fields reach the run record.
    const result = pageResult(value);
    if (fd === null) throw new Error("nothing was written");
    closeSync(fd);
    fd = null;
    renameSync(partPath, request.output);
    finish(0, {
      event: "done",
      codec: result.codec,
      container: result.container,
      frames: result.frames,
      mediabunnyVersion: result.mediabunnyVersion,
      output: request.output,
      bytes: statSync(request.output).size,
      encoder: "webcodecs",
      hardwareAcceleration: request.hardwareAcceleration,
      electronVersion: process.versions.electron,
      chromeVersion: process.versions.chrome,
      width: request.width,
      height: request.height,
      fps: request.fps,
      colorSpace: "bt709-limited",
    });
  } catch (e) {
    fail(`cannot write ${request.output}: ${e instanceof Error ? e.message : String(e)}`);
  }
});

/**
 * Whether process `pid` still runs. EPERM means it runs as another user: still alive. On Windows a
 * reused process ID would read as alive, but the plugin's process lives as long as the render.
 */
function running(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return (e as NodeJS.ErrnoException).code === "EPERM";
  }
}

// The plugin passes its own process ID. Its process is the only reader of the result: when
// it is gone (the app quit, the core crashed or was killed), stop at once and leave no partial file.
// Electron's main process cannot read a piped stdin on Windows, so the end of stdin cannot say so,
// and the core is killed without a chance to cancel the render.
const parentPid = Number(argument("--parent-pid"));
if (Number.isInteger(parentPid) && parentPid > 0) {
  const orphaned = (): void => {
    if (finished) return;
    // stderr may be gone with the parent too; the exit does not depend on this line.
    console.error(`render runtime: the parent process ${parentPid} exited; stopping and removing the partial file`);
    finish(1, { event: "error", message: `the parent process ${parentPid} exited` });
  };
  setInterval(() => {
    if (!running(parentPid)) orphaned();
  }, 250).unref();
}

/** The plugin asks to stop by creating the cancel file; the page stops after the frame in progress. */
function cancel(): void {
  if (cancelRequested || finished) return;
  cancelRequested = true;
  if (window && !window.webContents.isDestroyed()) window.webContents.send(CHANNEL.cancel);
  else finish(2, { event: "cancelled" });
}
const cancelFile = request?.cancelFile;
if (cancelFile) {
  setInterval(() => {
    if (existsSync(cancelFile)) cancel();
  }, 100).unref();
}

void app.whenReady().then(() => {
  serve();
  if (request) emit({ event: "started", electronVersion: process.versions.electron, chromeVersion: process.versions.chrome, frames });
  window = new BrowserWindow({
    width: 320,
    height: 240,
    show: false,
    focusable: false,
    skipTaskbar: true,
    paintWhenInitiallyHidden: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
      spellcheck: false,
    },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event) => event.preventDefault());
  window.webContents.on("render-process-gone", (_event, details) => fail(`the render page stopped (${details.reason})`));
  window.webContents.on("did-fail-load", (_event, code, description) => fail(`cannot load the render page: ${description} (${code})`));
  void window.loadURL(`${ORIGIN}/page.html`);
});

