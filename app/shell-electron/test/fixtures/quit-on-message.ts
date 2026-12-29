// Loaded into the built app before its own code (`electron -r <this, bundled> <app>`) by start-check.ts, whose plain
// starts have no debugger to quit the app through: it quits like the app's own Quit when the parent process asks.
import { app } from "electron";

process.on("message", (message) => {
  if (message === "quit") app.quit();
});
