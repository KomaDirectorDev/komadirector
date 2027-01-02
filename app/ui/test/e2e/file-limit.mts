// Loaded into every UI test file by run.mts (`--import`). node:test ends a test or hook that takes too long, but not a
// file that stays open after its tests, such as one that left a server or a core running: that would only end with the
// limit of the whole CI job, without a word. This ends such a file and says what was open. The timer does not keep a
// file open itself.
import type { ChildProcess } from "node:child_process";
import { subscribe } from "node:diagnostics_channel";
import { writeSync } from "node:fs";
import path from "node:path";

const limitMs = Number(process.env.KOMADIRECTOR_UI_FILE_LIMIT_MS);
if (!(limitMs > 0)) throw new Error("file-limit.mts needs KOMADIRECTOR_UI_FILE_LIMIT_MS (run.mts sets it)");

const children = new Set<ChildProcess>();
subscribe("child_process", (message) => {
  const child = (message as { process: ChildProcess }).process;
  children.add(child);
  child.once("exit", () => children.delete(child));
});

setTimeout(() => {
  const counts = new Map<string, number>();
  for (const kind of process.getActiveResourcesInfo()) counts.set(kind, (counts.get(kind) ?? 0) + 1);
  const open = [...counts].map(([kind, count]) => `${count} ${kind}`).join(", ") || "nothing";
  // Only the name of the program: its path and arguments can hold a user name or a token.
  const programs = [...children].map((child) => path.basename(child.spawnfile ?? "?")).join(", ") || "none";
  // Written at once: the process ends right after it.
  writeSync(2, `${path.basename(process.argv[1] ?? "?")} did not end within ${limitMs / 1000} s and is stopped. Open: ${open}. Programs still running: ${programs}.\n`);
  process.exit(1);
}, limitMs).unref();
