// Test tool: decodes a video in a hidden Electron window (WebCodecs through Mediabunny, as the
// render page does) and prints, for every frame, the mean colour of each cell of a grid.
//   electron probe/main.cjs <video> <columns> <rows>
// The window is never shown and never focusable. Built by render.test.ts.
import { BrowserWindow, app, ipcMain } from "electron";
import path from "node:path";

const [video, columns, rows] = process.argv.slice(-3);
app.disableHardwareAcceleration();
app.dock?.hide();

ipcMain.on("probe:done", (_event, result: unknown) => {
  process.stdout.write(`${JSON.stringify(result)}\n`);
  app.exit(0);
});

void app.whenReady().then(() => {
  const window = new BrowserWindow({
    show: false,
    focusable: false,
    skipTaskbar: true,
    webPreferences: { nodeIntegration: true, contextIsolation: false, sandbox: false, backgroundThrottling: false },
  });
  window.webContents.on("render-process-gone", () => app.exit(1));
  void window.loadFile(path.join(__dirname, "probe.html"), { query: { video: video!, columns: columns!, rows: rows! } });
});
