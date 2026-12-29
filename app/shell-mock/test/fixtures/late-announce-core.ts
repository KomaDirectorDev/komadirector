// A stand-in for the core that announces its project 300 ms after its ready line, as a slow machine can.
// Each start has a new opening for the same project. Like the real core it refuses a `shutdown` that names
// another opening (`stale`), and exits for its own.
import { randomUUID } from "node:crypto";
import { createInterface } from "node:readline";

const ANNOUNCE_DELAY_MS = 300;
const opening = randomUUID();
const tell = (event: Record<string, unknown>) => console.log(JSON.stringify(event));

createInterface({ input: process.stdin }).on("line", (line) => {
  const [command, expected] = line.trim().split(" ");
  if (command !== "shutdown") return;
  if (expected !== undefined && expected !== opening) tell({ event: "shutdown-busy", reason: "stale" });
  else process.exit(0);
});
tell({ event: "ready", port: 1 });
setTimeout(() => tell({ event: "project", folder: "/work/project", opening }), ANNOUNCE_DELAY_MS);
