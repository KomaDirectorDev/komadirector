// Runs the shared shell contract suite against the mock shell, with a real core started from Node.
import { contractSuite, type Recorder } from "@komadirector/shell-contract/testing";
import type { Json } from "@komadirector/shell-contract";
import { CoreProcess, developmentCore } from "@komadirector/shell-electron/core";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { createMockShell } from "../src/index.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");

contractSuite("mock", async () => {
  const config = await mkdtemp(path.join(tmpdir(), "komadirector-mock-"));
  const core = new CoreProcess({ ...developmentCore(coreDir), env: { KOMADIRECTOR_CONFIG_DIR: config } });
  const { bridge, driver } = createMockShell({
    core: {
      async start() {
        const status = await core.start();
        if (!status.endpoint) throw new Error(status.message ?? "core failed");
        return status.endpoint;
      },
      stop: async () => { await core.stop(); },
    },
  });
  return {
    kind: "mock",
    invoke: (command, args) => bridge.invoke(command, args),
    async record(event): Promise<Recorder> {
      const seen: Json[] = [];
      const off = bridge.listen(event, (p) => seen.push(p));
      return { payloads: async () => [...seen], stop: async () => off() };
    },
    stubOpenDialog: async (paths) => driver.stubOpenDialog(paths),
    stubSaveDialog: async (p) => driver.stubSaveDialog(p),
    dropFiles: async (paths) => driver.dropFiles(paths),
    clickMenu: async (command) => driver.clickMenu(command),
    disabledMenu: async () => [...driver.disabledMenu],
    windowTitle: async () => driver.title,
    windowTheme: async () => driver.theme,
    revealed: async () => [...driver.revealed],
    opened: async () => [...driver.opened],
    async close() {
      await core.stop();
      await rm(config, { recursive: true, force: true, maxRetries: 5 });
    },
  };
});
