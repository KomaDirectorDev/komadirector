// Loaded into the app under test before its own code (`electron -r <this, bundled> <app>`) by launch.ts. Adds a line to
// the launch's stages file for each child process the app loses, with its type, reason and exit code: the app
// itself logs only a lost page. Loaded this early because the network process starts before a test can ask for anything.
import { appendFileSync } from "node:fs";
import { app } from "electron";
import { type GoneChild, STAGES_FILE_ENV, goneLine } from "./app-record.ts";

const file = process.env[STAGES_FILE_ENV];
const note = (gone: GoneChild): void => {
  if (!file) return;
  try {
    appendFileSync(file, `${goneLine(gone, Date.now())}\n`);
  } catch {
    // the launch's folder is gone: the launch has ended
  }
};

app.on("child-process-gone", (_event, { type, serviceName, reason, exitCode }) => note({ type, serviceName, reason, exitCode }));
app.on("render-process-gone", (_event, _page, { reason, exitCode }) => note({ type: "Renderer", reason, exitCode }));
