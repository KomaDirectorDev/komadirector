// The parent process in probe-exit.test.ts: starts the command given as its arguments the way the plugin
// starts the runtime (its output piped to this process) and exits at once, so the runtime loses both its
// parent and the reader of its output. `<pid>` in the arguments becomes this process's ID.
import { spawn } from "node:child_process";

const [command, ...args] = process.argv.slice(2);
if (!command) throw new Error("usage: leaving-parent.ts <command> [arguments]");
const child = spawn(
  command,
  args.map((arg) => (arg === "<pid>" ? String(process.pid) : arg)),
  {
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
    // On Windows, Node ends its other children together with itself, which would hide the bug. Python (the
    // core) does not.
    detached: true,
  },
);
child.once("spawn", () => process.exit(0));
child.once("error", (e) => {
  console.error(e);
  process.exit(1);
});
