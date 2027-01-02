// Runs the UI tests of this folder (`npm run test:ui`): three test files at a time, then the ones that
// measure time alone. Some files run several cores and pages themselves, so more than three can be up at once. Files
// can run side by side (in Chromium and WebKit) because each has a core, a page server, a browser and folders of its
// own (harness.ts).
import { spawnSync } from "node:child_process";
import { readdirSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

/**
 * Files that another file's load could make fail:
 * - memory-latency has a limit on a measured time;
 * - timeline plays in real time and compares which items were shown. A player that is late skips frames, so a page that
 *   stalls for about 0.3 s misses an item, and CI does not retry a failed comparison;
 * - leave-typed and leave-unapplied each run three browsers and cores of their own (PARTS = 3), so running them side
 *   by side with other files would put seven browsers and cores on a four-core runner at once.
 */
const ALONE = ["leave-typed.test.ts", "leave-unapplied.test.ts", "memory-latency.test.ts", "timeline.test.ts"];

const files = readdirSync(import.meta.dirname).filter((name) => name.endsWith(".test.ts")).sort();
const missing = ALONE.filter((name) => !files.includes(name));
if (missing.length > 0) throw new Error(`run.mts names files that do not exist: ${missing.join(", ")}`);

/**
 * A test or hook that waits for ever fails after this, and node:test names it with its file and line. Well above the
 * longest one (64 s in CI, 92 s on a busy computer). Playwright's own waits end after 30 s, but not `page.evaluate` or a
 * test's own promise.
 */
const TEST_LIMIT_MS = 5 * 60_000;
/** A file that stays open is stopped after this for each browser it runs in (file-limit.mts); the longest takes 2 to 5 minutes. */
const FILE_LIMIT_MS = 15 * 60_000;
const browsers = (process.env.KOMADIRECTOR_BROWSERS ?? "chromium,webkit").split(",").filter((name) => name.trim()).length;
const env = { ...process.env, KOMADIRECTOR_UI_FILE_LIMIT_MS: String(FILE_LIMIT_MS * Math.max(1, browsers)) };
const limits = [`--test-timeout=${TEST_LIMIT_MS}`, "--import", pathToFileURL(path.join(import.meta.dirname, "file-limit.mts")).href];

/** Runs `names` with node:test and says whether all passed. */
function run(names: string[], concurrency: number): boolean {
  const args = ["--test", `--test-concurrency=${concurrency}`, ...limits, ...names.map((name) => path.join(import.meta.dirname, name))];
  const { status, error } = spawnSync(process.execPath, args, { stdio: "inherit", env });
  if (error) console.error(error);
  return status === 0;
}

// Both always run, so a failure in the first does not hide the result of the second.
const together = run(files.filter((name) => !ALONE.includes(name)), 3);
const alone = run(ALONE, 1);
process.exit(together && alone ? 0 : 1);
