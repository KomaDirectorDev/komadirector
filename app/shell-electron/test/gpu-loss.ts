// Tries to provoke the freeze: takes the GPU process away from the built app while it starts, and looks whether
// the main process goes on. Not a test: `ci.yml` runs it only by hand (start check, modes "gpu-loss"), on the
// runner, whose session has no screen. It refuses to run anywhere else. One app at a time, without a debugger.
//
// The suspicion: the main process waits for ever when the GPU process goes away during a synchronous call to it. So
//   hold    a paused GPU process that is then ended should freeze the app,
//   resume  one that is paused as long but goes on should not,
//   kill    one that is ended at once should freeze it seldom (the call has to be under way),
//   nogpu   hold with --disable-gpu should not, because there is no such call.
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { type Outcome, type Start, hasNoScreen, startOnce } from "./start-check.ts";

/**
 * How old the GPU process is when it is taken away. In run 51473638520 many ended by themselves within about 2 s, and the
 * app that froze did so then, so most delays are short. It takes some tens of ms to find the process, so 0 means as soon
 * as it is found; the log has the real age.
 */
const DELAYS_MS = [0, 100, 200, 400, 800];
/** Each delay is tried this often in every variant, if the time allows. */
const ROUNDS = 2;
/** No new start after this: the step has 15 min, and one start can take 2 min and its record and kill 40 s. */
const LAST_START_MS = 11 * 60_000;
/** How long gpu-loss.ps1 may take to tell the rest once the app is gone: it may still be in its 2 s pause. */
const TELL_LIMIT_MS = 5_000;

const VARIANTS = [
  { name: "hold", action: "hold", mode: "plain" },
  { name: "resume", action: "resume", mode: "plain" },
  { name: "kill", action: "kill", mode: "plain" },
  { name: "nogpu", action: "hold", mode: "nogpu" },
] as const;

interface Trial {
  variant: string;
  delay: number;
  outcome: Outcome | null;
  killed: boolean;
  died: boolean;
  /** Whether gpu-loss.ps1 did what it was told to; other trials say nothing. */
  done: boolean;
}

/** gpu-loss.ps1, ready for a process ID. */
export interface GpuTaker {
  from(pid: number): void;
  /** What it did (`ok`) or why it could not. */
  result: Promise<{ ok: boolean; line: string }>;
  /** How the GPU process ended, by whatever cause: its age and exit code. Empty while it runs. */
  seen(): string[];
  /** Resolves when it has told everything and ended, or after `ms`. */
  ended(ms: number): Promise<void>;
  /** It waits for the end of the GPU process until then. */
  stop(): void;
}

export async function takeGpu(action: string, delay: number, more: string[] = []): Promise<GpuTaker> {
  const args = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path.join(import.meta.dirname, "gpu-loss.ps1"), "-Action", action, "-DelayMs", String(delay), ...more];
  const helper = spawn("powershell.exe", args, { stdio: ["pipe", "pipe", "pipe"], windowsHide: true });
  let output = "";
  const told = (): RegExpExecArray | null => /^(done|failed): (.*?)\r?\n/m.exec(output);
  const ready = new Promise<void>((resolve) => {
    const read = (text: Buffer): void => {
      output += text.toString();
      if (output.includes("waiting")) resolve();
    };
    helper.stdout.on("data", read);
    helper.stderr.on("data", read);
    helper.once("close", () => resolve());
  });
  helper.stdin.on("error", () => undefined); // it has ended already: `result` says so
  const result = new Promise<{ ok: boolean; line: string }>((resolve) => {
    helper.once("error", (error) => resolve({ ok: false, line: String(error) }));
    const read = (): void => {
      const line = told();
      if (line) resolve({ ok: line[1] === "done", line: line[2]! });
    };
    helper.stdout.on("data", read); // after the listener above, which adds the text
    helper.once("close", () => {
      read();
      resolve({ ok: false, line: output.trim().split(/\r?\n/).at(-1) ?? "" });
    });
  });
  const closed = new Promise<void>((resolve) => helper.once("close", () => resolve()).once("error", () => resolve()));
  await Promise.race([ready, result]);
  return { from: (pid) => helper.stdin.end(`${pid}\n`), result, seen: () => [...output.matchAll(/^seen: (.*?)\r?\n/gm)].map((line) => line[1]!), ended: (ms) => Promise.race([closed, sleep(ms, undefined, { ref: false })]), stop: () => helper.kill() };
}

/** The trials as a Markdown table, one row per variant. */
export function table(trials: readonly Trial[]): string {
  const rows = VARIANTS.map(({ name }) => {
    const own = trials.filter((t) => t.variant === name && t.done);
    const count = (outcome: Outcome): number => own.filter((t) => t.outcome === outcome).length;
    const frozen = own.filter((t) => t.outcome === "frozen").map((t) => t.delay);
    const died = own.filter((t) => t.died).length;
    const other = own.length - count("ready") - count("frozen");
    const missed = trials.filter((t) => t.variant === name && !t.done);
    return `| ${name} | ${own.length} | ${count("frozen")} | ${frozen.join(", ") || "-"} | ${count("ready") - died} | ${own.filter((t) => t.killed).length} | ${died} | ${other} | ${missed.length} | ${missed.filter((t) => t.outcome === "frozen").length} |`;
  });
  return ["| variant | starts | frozen | at delay (ms) | ready | ready, then did not quit | ready, then ended by itself | other | GPU process not taken | of these frozen |", "|---|--:|--:|---|--:|--:|--:|--:|--:|--:|", ...rows].join("\n");
}

async function main(): Promise<void> {
  if (!(await hasNoScreen())) throw new Error("gpu-loss runs only as a Windows service (the CI runner), where no window can reach a screen");
  const began = Date.now();
  const trials: Trial[] = [];
  // Every variant at one delay before the next delay, so a run that is cut short still compares them.
  for (const delay of Array.from({ length: ROUNDS }, () => DELAYS_MS).flat()) {
    for (const { name, action, mode } of VARIANTS) {
      if (Date.now() - began > LAST_START_MS) break;
      const helper = await takeGpu(action, delay);
      const start: Start = await startOnce(mode, { spawned: (pid) => helper.from(pid) });
      await helper.ended(TELL_LIMIT_MS);
      const seen = helper.seen();
      helper.stop();
      const { ok, line } = await helper.result;
      trials.push({ variant: name, delay, outcome: start.outcome, killed: start.killed, died: start.died === true, done: ok });
      console.log(`${name}, ${delay} ms: ${start.outcome}${start.killed ? ", did not quit" : start.died ? `, then ended by itself (exit code ${start.exitCode ?? "unknown"})` : ""} after ${start.ms} ms (${line})${seen.map((text) => `\n  ${text}`).join("")}`);
      if (process.env.GITHUB_STEP_SUMMARY) {
        writeFileSync(process.env.GITHUB_STEP_SUMMARY, `### GPU process taken away at start\n\n${table(trials)}\n\nWhat each stuck app was doing is in the log.\n`); // this step's own file
      }
    }
  }
  console.log(table(trials));
  // A freeze counts also when nothing was taken: the GPU process can end by itself.
  if (!trials.some((t) => t.done)) throw new Error("the GPU process was never taken away");
}

if (import.meta.main) {
  main().then(
    () => process.exit(0),
    (error: unknown) => {
      console.error(error);
      process.exit(1);
    },
  );
}
