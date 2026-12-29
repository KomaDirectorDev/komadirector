// Preloaded into the render runtime by probe-exit.test.ts (`electron -r <this, bundled> main.cjs`), before
// main.cjs. Electron reports an uncaught exception of its main process in a blocking native error box.
// This stand-in writes the text to a file instead, so a failing test finds the box in that file and no
// window ever appears on the screen of the machine that runs the tests.
import { app, dialog } from "electron";
import { appendFileSync } from "node:fs";

const file = process.env.KOMADIRECTOR_TEST_DIALOG_FILE;
if (!file) throw new Error("KOMADIRECTOR_TEST_DIALOG_FILE is not set");

dialog.showErrorBox = (title, content) => {
  appendFileSync(file, `${title}\n${content}\n`);
};

// The uncaught-exception test: throw outside every handler of main.cjs once Electron is ready.
if (process.env.KOMADIRECTOR_TEST_THROW) {
  void app.whenReady().then(() =>
    setImmediate(() => {
      throw new Error("thrown by the test");
    }),
  );
}
