// Preload: exposes exactly the shell contract's bridge to the page, nothing more (rule 4).
// File drops are turned into `file.drop` events with absolute paths here, where `webUtils` can read them.
import type { Json } from "@komadirector/shell-contract";
import { BRIDGE_KEY, type BridgeResult, IPC_EVENT, IPC_INVOKE, type ShellBridge } from "@komadirector/shell-contract/ipc";
import { contextBridge, ipcRenderer, type IpcRendererEvent, webUtils } from "electron";

type Handler = (payload: Json) => void;
const local = new Map<string, Set<Handler>>();

function emitLocal(event: string, payload: Json): void {
  for (const handler of local.get(event) ?? []) handler(payload);
}

const bridge: ShellBridge = {
  kind: "electron",
  invoke: (command, args) => ipcRenderer.invoke(IPC_INVOKE, command, args) as Promise<BridgeResult>,
  listen: (event, handler) => {
    const listener = (_e: IpcRendererEvent, name: string, payload: Json): void => {
      if (name === event) handler(payload);
    };
    ipcRenderer.on(IPC_EVENT, listener);
    let set = local.get(event);
    if (!set) local.set(event, (set = new Set()));
    set.add(handler);
    return () => {
      ipcRenderer.off(IPC_EVENT, listener);
      set.delete(handler);
    };
  },
};

// Dropping files must never navigate the window; it reports their paths instead.
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  e.preventDefault();
  const paths = Array.from(e.dataTransfer?.files ?? [], (f) => webUtils.getPathForFile(f)).filter((p) => p !== "");
  if (paths.length > 0) emitLocal("file.drop", { paths });
});

contextBridge.exposeInMainWorld(BRIDGE_KEY, bridge);
