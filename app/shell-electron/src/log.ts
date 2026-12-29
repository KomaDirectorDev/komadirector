/**
 * The shell's log (docs/logging.md): one `shell-<time>-<pid>.log` per run in the app log
 * folder, next to the core's `core-<time>-<pid>.log`, capped in bytes with one older copy; older
 * runs are pruned. Lines from the main process (`shell-main`) and from the UI (`renderer`, through
 * the `log.write` contract command) go here. Plain Node, no Electron, so it is unit tested directly.
 *
 * Every record is redacted whole (redact.ts), then made one physical line, then cut to
 * `MAX_RECORD_CHARS`. Lines are queued and written asynchronously by one serialized drain, so the
 * main process never waits on the disk; `flush()` resolves once that drain has written everything
 * queued (the app awaits it at quit). The queue is bounded, so a flood drops lines and says how many. A write that fails (disk full, folder gone) is dropped and counted, never
 * thrown; a removed folder is created again.
 *
 * `RendererBudget` limits what the renderer may log (records and bytes per window, per sender and
 * in total): the renderer is the least trusted writer. It is charged the exact bytes each line takes
 * in the file (`write`'s `admit`).
 *
 * Line format, the same as the core's:
 *   2026-12-16T10:00:00.123+09:00 INFO    shell-main core: the core is ready
 */
import type { LogWriteArgs, UiLogEvent } from "@komadirector/shell-contract";
import { readdirSync, rmSync, statSync } from "node:fs";
import { appendFile, mkdir, rename, stat } from "node:fs/promises";
import path from "node:path";
import { cap, oneLine, redact } from "./redact.ts";

export type LogLevel = "debug" | "info" | "warning" | "error";
const ORDER: Record<LogLevel, number> = { debug: 10, info: 20, warning: 30, error: 40 };

export const LOG_PREFIX = "shell-";
export const MAX_BYTES = 5 * 1024 * 1024;
/** Runs whose files are kept, this one included. */
export const KEEP_LIFETIMES = 10;
/** A record longer than this (after redaction) is cut, marked `… (truncated)`. */
export const MAX_RECORD_CHARS = 16_000;
/** Lines waiting to be written; more are dropped and counted. */
export const MAX_QUEUED = 2_000;
/** How long lines wait before they are written. */
export const FLUSH_DELAY_MS = 50;
/** After a failed rotation, how long before trying again. */
const ROTATE_RETRY_MS = 5_000;

/** A level name (any case, `warn` too), or undefined when it is not one. */
export function parseLevel(value: unknown): LogLevel | undefined {
  if (typeof value !== "string") return undefined;
  const v = value.trim().toLowerCase();
  if (v === "warn") return "warning";
  return v in ORDER ? (v as LogLevel) : undefined;
}

const pad = (n: number, w = 2): string => String(Math.abs(n)).padStart(w, "0");

/** Local time with milliseconds and the UTC offset, like the core's lines. */
export function timestamp(date: Date = new Date()): string {
  const offset = -date.getTimezoneOffset();
  const sign = offset >= 0 ? "+" : "-";
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}` +
    `${sign}${pad(Math.trunc(offset / 60))}:${pad(offset % 60)}`
  );
}

/** `shell-YYYYMMDD-HHMMSS-<pid>.log`: one file per run, so two shells never share one. */
export function lifetimeFileName(date: Date = new Date(), pid: number = process.pid): string {
  const stamp =
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}` +
    `-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`;
  return `${LOG_PREFIX}${stamp}-${pid}.log`;
}

const RUN_FILE = /^(.+\.log)(?:\.\d+)?$/;

/**
 * Deletes all but the newest `keep` runs' files with `prefix` in `dir`, best effort: a file that
 * cannot be deleted is left and the others still are, and nothing here throws (it runs while the
 * app starts). A run is `<prefix><time>-<pid>.log` with its copies (`.log.1`), or copies left
 * without their file. Newest: the latest time in the name, then (runs started in the same second)
 * the newest file's modification time, never the pid.
 */
export function prune(dir: string, prefix: string, keep: number): void {
  let names: string[];
  try {
    names = readdirSync(dir);
  } catch {
    return;
  }
  const runs = new Map<string, { stamp: string; mtime: number; files: string[] }>();
  for (const name of names) {
    const base = RUN_FILE.exec(name)?.[1];
    if (!base || !name.startsWith(prefix)) continue;
    let mtime: number;
    try {
      const stat = statSync(path.join(dir, name));
      if (!stat.isFile()) continue;
      mtime = stat.mtimeMs;
    } catch {
      continue;
    }
    const run = runs.get(base) ?? { stamp: base.slice(prefix.length).replace(/-[^-]*$/, ""), mtime, files: [] };
    run.mtime = Math.max(run.mtime, mtime);
    run.files.push(name);
    runs.set(base, run);
  }
  const newestFirst = [...runs.values()].sort((a, b) => (a.stamp === b.stamp ? b.mtime - a.mtime : a.stamp < b.stamp ? 1 : -1));
  for (const run of newestFirst.slice(Math.max(0, keep))) {
    for (const name of run.files) {
      try {
        rmSync(path.join(dir, name), { force: true });
      } catch {
        // held open or not deletable: left for a later start
      }
    }
  }
}

/** The shell's text for each UI log event: the UI names the event, the shell words it. */
const UI_EVENT_TEXT: Record<UiLogEvent, string> = {
  "project.command-failed": "a project command failed",
  "project.command-not-run": "a project command the user chose was not run",
  "project.changed-refused": "the core refused a change made for a project that is no longer open; reading it again",
  "project.opening-unknown": "a change was sent before the open project was known",
  "core.status-failed": "reading core status failed",
  "core.health-retrying": "retrying the core health check",
  "core.health-failed": "the core health check failed",
  "core.health-recovered": "the core health check succeeded after retry",
  "core.reconnect-requested": "the user requested reconnecting to the core",
  "core.restart-requested": "the user requested restarting the core",
  "core.restart-failed": "restarting the core failed",
};

/** One renderer record as the shell writes it: the module column, the message and the context. */
export interface RendererRecord {
  module: string;
  message: string;
  context: LogContext;
}

/**
 * What the shell writes for a `log.write` record. By default only the closed event and
 * its typed fields, in the shell's words: `project.command-failed: a project command failed (TypeError)`.
 * The renderer is the least trusted writer and its free text may quote anything the page held, so
 * its module, message, project and job are added only in diagnostic mode.
 */
export function rendererRecord(args: LogWriteArgs, diagnostic: boolean): RendererRecord {
  const fields = [args.command, args.reason, args.error].filter((field) => field !== undefined);
  const typed = `${UI_EVENT_TEXT[args.event]}${fields.length > 0 ? ` (${fields.join(", ")})` : ""}`;
  if (!diagnostic) return { module: args.event, message: typed, context: {} };
  const where = args.module ? ` in ${args.module}` : "";
  const message = `${typed}${where}${args.message ? `: ${args.message}` : ""}`;
  return { module: args.event, message, context: { project: args.project, job: args.job } };
}

/**
 * Writes a `log.write` record as `rendererRecord` words it, from the `renderer` source. `admit` is
 * asked first with the exact bytes the line takes in the file (`FileLogger.write`), so the renderer's
 * budget is charged what is written. Returns whether the line was queued.
 */
export function writeRendererRecord(
  logger: FileLogger,
  args: LogWriteArgs,
  diagnostic: boolean,
  admit?: (bytes: number) => boolean,
): boolean {
  const record = rendererRecord(args, diagnostic);
  return logger.write(args.level, "renderer", record.module, record.message, record.context, admit);
}

/**
 * Where a renderer console message came from, for the log: the script's file name from its URL,
 * without folders, query or fragment; `page` when that is not a plain file name.
 */
export function consoleSource(sourceId: string): string {
  let name = sourceId;
  try {
    name = new URL(sourceId).pathname;
  } catch {
    // not a URL: take the last part as it is
  }
  const last = name.split(/[\\/]/).pop() ?? "";
  return /^[\w.-]{1,100}$/.test(last) ? last : "page";
}

export interface FileLoggerOptions {
  /** The log folder; created when missing. */
  dir: string;
  /** The file name; a new `shell-<time>-<pid>.log` by default. */
  file?: string;
  level?: LogLevel;
  maxBytes?: number;
  /** Older runs' files kept (this run's included); 0 disables pruning. */
  keep?: number;
  /** Also write warnings and errors to stderr (development; the packaged app has no console). */
  echo?: boolean;
  /** The file operations, replaced in tests (to hold a write in flight). */
  fs?: Partial<LogFs>;
}

/** The asynchronous file operations the logger uses (`node:fs/promises`). */
export interface LogFs {
  appendFile(file: string, text: string, encoding: "utf8"): Promise<void>;
  mkdir(dir: string, options: { recursive: true }): Promise<unknown>;
  rename(from: string, to: string): Promise<void>;
  stat(file: string): Promise<{ size: number }>;
}

export interface LogContext {
  project?: string | undefined;
  job?: string | undefined;
}

/** Lines written in one append, at most (a whole queue at once could pass the cap by far). */
const CHUNK_BYTES = 64 * 1024;
/** Echo to stderr only while less than this is waiting in its buffer (a console nobody reads). */
const ECHO_BACKLOG_BYTES = 64 * 1024;

interface Queued {
  line: string;
  echo: boolean;
}

/**
 * The shell's log file (module comment). Records are queued and written asynchronously by one
 * serialized drain, one append at a time, so the main process never waits on the disk and no write
 * or rotation ever overlaps another; `flush()` waits for that drain (quit, tests). Rotation keeps
 * the previous copy until the active file has been renamed over it.
 */
export class FileLogger {
  readonly dir: string;
  readonly file: string;
  level: LogLevel;
  /** Lines lost: queue full, write failed, or the file could not be rotated. */
  dropped = 0;
  private readonly maxBytes: number;
  private readonly echo: boolean;
  private size: number | null = null;
  private queue: Queued[] = [];
  private timer: NodeJS.Timeout | null = null;
  private retryAt = 0;
  private reported = 0;
  private writing: Promise<void> | null = null;
  private readonly fs: LogFs;

  constructor(options: FileLoggerOptions) {
    this.dir = options.dir;
    this.fs = { appendFile, mkdir, rename, stat, ...options.fs };
    this.file = path.join(options.dir, options.file ?? lifetimeFileName());
    this.level = options.level ?? "info";
    this.maxBytes = options.maxBytes ?? MAX_BYTES;
    this.echo = options.echo ?? false;
    const keep = options.keep ?? KEEP_LIFETIMES;
    if (keep > 0) prune(this.dir, LOG_PREFIX, keep - 1);
  }

  /**
   * Queues one record: `source` is `shell-main` or `renderer`, `module` says where in it. A record
   * below the level is not formatted. `admit`, when given, is asked with the exact UTF-8 bytes the
   * line takes in the file (the formatted, redacted, escaped and capped line and its newline); a
   * record it refuses is not written (the renderer's budget). Returns whether it was queued.
   */
  write(level: LogLevel, source: string, module: string, message: string, context: LogContext = {}, admit?: (bytes: number) => boolean): boolean {
    if (ORDER[level] < ORDER[this.level]) return false;
    const ids = Object.entries(context).filter(([, v]) => v).map(([k, v]) => `${k}=${String(v)}`);
    const record = `${timestamp()} ${level.toUpperCase().padEnd(7)} ${source} ${module}${ids.length ? ` [${ids.join(" ")}]` : ""}: ${message}`;
    // Redact the whole record first, so a cut never leaves part of a secret behind.
    const line = cap(oneLine(redact(record)), MAX_RECORD_CHARS);
    if (admit && !admit(Buffer.byteLength(line) + 1)) return false;
    if (this.queue.length >= MAX_QUEUED) {
      this.dropped++;
      return false;
    }
    this.queue.push({ line, echo: this.echo && ORDER[level] >= ORDER.warning });
    this.timer ??= setTimeout(() => {
      this.timer = null;
      void this.drain();
    }, FLUSH_DELAY_MS);
    return true;
  }

  /**
   * Writes the queued lines now and resolves once everything queued is on disk (or counted as
   * dropped). It joins the one serialized drain: an append or rotation already in flight finishes
   * first, and lines queued meanwhile follow it in order. Never rejects. The app awaits it at quit.
   */
  async flush(): Promise<void> {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    while (this.writing || this.queue.length) await (this.writing ?? this.drain());
  }

  /** Whether lines are queued or being written (quit waits for `flush()` only then). */
  get busy(): boolean {
    return this.writing !== null || this.queue.length > 0;
  }

  /** Resolves once everything queued so far is written (tests): the same as `flush()`. */
  idle(): Promise<void> {
    return this.flush();
  }

  /** A logger for one module of the main process. */
  for(module: string): ModuleLogger {
    const at = (level: LogLevel) => (message: string, context?: LogContext) => this.write(level, "shell-main", module, message, context);
    return { debug: at("debug"), info: at("info"), warning: at("warning"), error: at("error") };
  }

  /**
   * Writes the queue asynchronously, one append after another (never two at once). With nothing
   * queued it starts nothing: a timer that fires after the running drain already took its lines
   * must not leave a settled drain behind, or `busy` would stay true and `flush()` would spin.
   */
  private drain(): Promise<void> {
    if (this.writing) return this.writing;
    if (!this.queue.length) return Promise.resolve();
    this.writing = (async () => {
      // Yield first, so `this.writing` is set before the `finally` below clears it (one drain at a time).
      await Promise.resolve();
      try {
        let chunk: Queued[] | undefined;
        while ((chunk = this.chunks(1)[0])) await this.appendAsync(chunk);
      } finally {
        this.writing = null;
      }
    })();
    return this.writing;
  }

  /**
   * Takes up to `max` chunks of queued lines off the queue, each at most `CHUNK_BYTES` and half the
   * cap (so one chunk always fits a freshly rotated file).
   */
  private chunks(max: number): Queued[][] {
    const limit = Math.min(CHUNK_BYTES, Math.floor(this.maxBytes / 2));
    const out: Queued[][] = [];
    while (this.queue.length && out.length < max) {
      const chunk: Queued[] = [];
      let bytes = 0;
      while (this.queue.length) {
        const size = Buffer.byteLength(this.queue[0]!.line) + 1;
        if (chunk.length && bytes + size > limit) break;
        bytes += size;
        chunk.push(this.queue.shift()!);
      }
      out.push(chunk);
    }
    return out;
  }

  /** The text of one append: a pending drop notice, then the lines. */
  private text(chunk: Queued[]): { text: string; notice: number } {
    const notice = this.dropped - this.reported;
    const head = notice > 0 ? `${timestamp()} WARNING shell-main log: ${notice} records dropped\n` : "";
    return { text: head + chunk.map((q) => `${q.line}\n`).join(""), notice: notice > 0 ? this.dropped : this.reported };
  }

  private echoLines(chunk: Queued[]): void {
    for (const q of chunk) {
      if (q.echo && process.stderr.writableLength < ECHO_BACKLOG_BYTES) process.stderr.write(`${q.line}\n`);
    }
  }

  private async appendAsync(chunk: Queued[]): Promise<void> {
    const { text, notice } = this.text(chunk);
    const bytes = Buffer.byteLength(text);
    try {
      if (this.size === null) this.size = await this.sizeAsync();
      if (this.size > 0 && this.size + bytes > this.maxBytes && !(await this.rotateAsync())) {
        this.dropped += chunk.length;
        return;
      }
      try {
        await this.fs.appendFile(this.file, text, "utf8");
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
        // The folder was removed while the app ran: create it again.
        await this.fs.mkdir(this.dir, { recursive: true });
        this.size = 0;
        await this.fs.appendFile(this.file, text, "utf8");
      }
      this.size += bytes;
      this.reported = notice;
      this.echoLines(chunk);
    } catch {
      this.dropped += chunk.length;
      this.size = null;
    }
  }

  /**
   * file → file.1, replacing the older copy only by the rename itself, so a failed rotation keeps
   * it. A file that is already gone counts as rotated (the next append creates it again). False
   * when the file cannot be moved yet (another program holds it): retried after a few seconds.
   */
  private async rotateAsync(): Promise<boolean> {
    if (Date.now() < this.retryAt) return false;
    try {
      await this.fs.rename(this.file, `${this.file}.1`);
    } catch (error) {
      if (!this.rotated(error)) return false;
    }
    this.size = 0;
    return true;
  }

  private async sizeAsync(): Promise<number> {
    try {
      return (await this.fs.stat(this.file)).size;
    } catch {
      return 0;
    }
  }

  /** Whether a failed rename still leaves room (the file is gone); otherwise wait before retrying. */
  private rotated(error: unknown): boolean {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return true;
    this.retryAt = Date.now() + ROTATE_RETRY_MS;
    return false;
  }
}


export interface ModuleLogger {
  debug(message: string, context?: LogContext): void;
  info(message: string, context?: LogContext): void;
  warning(message: string, context?: LogContext): void;
  error(message: string, context?: LogContext): void;
}

export interface BudgetOptions {
  windowMs?: number;
  perSenderRecords?: number;
  perSenderBytes?: number;
  totalRecords?: number;
  totalBytes?: number;
  now?: () => number;
}

/**
 * How much the renderer may log: per sender (window) and in total, records and bytes per window
 * of time. `take()` says whether one more record fits; refused records are counted in `dropped`,
 * and `takeDropped()` hands the count over once so the caller can log it.
 */
export class RendererBudget {
  dropped = 0;
  private readonly windowMs: number;
  private readonly limits: { senderRecords: number; senderBytes: number; totalRecords: number; totalBytes: number };
  private readonly now: () => number;
  private windowStart = 0;
  private total = { records: 0, bytes: 0 };
  private senders = new Map<number, { records: number; bytes: number }>();

  constructor(options: BudgetOptions = {}) {
    this.windowMs = options.windowMs ?? 10_000;
    this.limits = {
      senderRecords: options.perSenderRecords ?? 200,
      senderBytes: options.perSenderBytes ?? 256 * 1024,
      totalRecords: options.totalRecords ?? 400,
      totalBytes: options.totalBytes ?? 512 * 1024,
    };
    this.now = options.now ?? Date.now;
  }

  /** Whether one more record of `bytes` (all its fields, as written) fits for `sender`; counts it if so. */
  take(sender: number, bytes: number): boolean {
    const now = this.now();
    if (now - this.windowStart >= this.windowMs) {
      this.windowStart = now;
      this.total = { records: 0, bytes: 0 };
      this.senders.clear();
    }
    const used = this.senders.get(sender) ?? { records: 0, bytes: 0 };
    if (
      used.records + 1 > this.limits.senderRecords ||
      used.bytes + bytes > this.limits.senderBytes ||
      this.total.records + 1 > this.limits.totalRecords ||
      this.total.bytes + bytes > this.limits.totalBytes
    ) {
      this.dropped++;
      return false;
    }
    used.records++;
    used.bytes += bytes;
    this.senders.set(sender, used);
    this.total.records++;
    this.total.bytes += bytes;
    return true;
  }

  /** The records refused since the last call (0 when none). */
  takeDropped(): number {
    const n = this.dropped;
    this.dropped = 0;
    return n;
  }
}
