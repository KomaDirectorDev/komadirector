// The render page's only bridge to the main process: the job's settings, encoded bytes out,
// progress and the cancel request. Bundled into one CommonJS file (a sandboxed preload).
import { contextBridge, ipcRenderer } from "electron";
import { CHANNEL, type Encoders, type PageResult, type PageSetup, type RenderBridge } from "./protocol.ts";

const bridge: RenderBridge = {
  setup: () => ipcRenderer.invoke(CHANNEL.config) as Promise<PageSetup>,
  write: (position, data) => ipcRenderer.invoke(CHANNEL.write, position, data) as Promise<void>,
  progress: (frame) => ipcRenderer.send(CHANNEL.progress, frame),
  done: (result: PageResult) => ipcRenderer.send(CHANNEL.done, result),
  probed: (encoders: Encoders) => ipcRenderer.send(CHANNEL.probed, encoders),
  fail: (message) => ipcRenderer.send(CHANNEL.fail, message),
  onCancel: (listener) => {
    ipcRenderer.once(CHANNEL.cancel, () => listener());
  },
};

contextBridge.exposeInMainWorld("komaDirectorRender", bridge);
