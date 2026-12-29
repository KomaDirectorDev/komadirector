// Smoke test of an installed or unpacked app: starts the packaged executable off screen and
// without focus (KOMADIRECTOR_TEST=1), connects over the Chrome DevTools protocol (the fuses forbid
// Node's --inspect), and checks that the UI loads from komadirector://ui, the core becomes ready and
// lists the bundled plugins healthy: the render plugin, whose health check starts the render runtime
// with the app's own executable from the installed layout, and the built-in CV plugins, which load
// numpy and OpenCV from the bundle.
//
//   node scripts/smoke-installed.mts "<install folder>/KomaDirector.exe" [--compositing=cpu]
//
// The app's Chromium profile and the core's settings go to a temporary folder (removed afterwards),
// never to the user's real ones. Exits non-zero on failure, after 5 min of checks at the latest (plus the
// record and the cleanup), and says at which step (smoke-app.mts). Never shows a window or takes focus.
//
// The app starts as users run it. --compositing=cpu is for ci.yml only, in every run: it adds
// --disable-gpu-compositing, as the Electron suites do, because an app whose GPU process goes away while it
// starts can freeze for good. Such a run shows no fault that needs GPU compositing.
import { parseArgs } from "node:util";
import { smokeApp } from "./smoke-app.mts";

const { values, positionals } = parseArgs({ options: { compositing: { type: "string", default: "product" } }, allowPositionals: true });
const exe = positionals[0];
if (!exe || positionals.length > 1 || !["cpu", "product"].includes(values.compositing)) {
  throw new Error("usage: smoke-installed.mts <path to the app executable> [--compositing=cpu|product]");
}
const passed = await smokeApp([exe], { cpuCompositing: values.compositing === "cpu" });
// End by draining the event loop, not process.exit(): on Windows, exiting while fetch's sockets are
// still closing can abort Node with a libuv assertion (UV_HANDLE_CLOSING in win/async.c) after
// every check passed. The unref'd timer only ends a loop that something still holds open.
process.exitCode = passed ? 0 : 1;
setTimeout(() => process.exit(passed ? 0 : 1), 15_000).unref();
