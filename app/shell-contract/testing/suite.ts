/**
 * The shared shell contract test suite. Every shell runs it through a {@link ContractHarness}:
 * `shell-mock` in Node, `shell-electron` in a real Electron window, a future `shell-tauri` the same way.
 * Tests talk to the shell only through its {@link ShellBridge} level, as the UI does.
 */
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { z } from "zod";
import {
  type BridgeResult,
  COMMAND_NAMES,
  type CommandName,
  type EventName,
  type Json,
  MenuCommand,
  SecretName,
  ShellKind,
  type Theme,
  commands,
  events,
} from "../src/index.ts";

/** Collects one event's payloads from the moment it was created. */
export interface Recorder {
  payloads(): Promise<Json[]>;
  stop(): Promise<void>;
}

/** What a shell must let the suite do. "OS side" methods play the user or the OS. */
export interface ContractHarness {
  kind: ShellKind;
  /** Calls the bridge's `invoke` exactly as the UI would. */
  invoke(command: string, args: Json): Promise<BridgeResult>;
  record(event: string): Promise<Recorder>;
  // OS side
  /** The next open dialog returns these paths (`null`: the user cancels). */
  stubOpenDialog(paths: string[] | null): Promise<void>;
  stubSaveDialog(path: string | null): Promise<void>;
  /** Drops existing files on the window. */
  dropFiles(paths: string[]): Promise<void>;
  clickMenu(command: MenuCommand): Promise<void>;
  /** The menu commands whose items are shown disabled now, in `MenuCommand` order. */
  disabledMenu(): Promise<MenuCommand[]>;
  windowTitle(): Promise<string>;
  windowTheme(): Promise<Theme>;
  /** Paths passed to the OS file manager so far. */
  revealed(): Promise<string[]>;
  /** Paths handed to their default app so far (`path.open`). */
  opened(): Promise<string[]>;
  close(): Promise<void>;
}

async function until<T>(read: () => Promise<T>, done: (value: T) => boolean, what: string, ms = 20_000): Promise<T> {
  const deadline = Date.now() + ms;
  for (;;) {
    const value = await read();
    if (done(value)) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}; last value: ${JSON.stringify(value)}`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

export function contractSuite(name: string, start: () => Promise<ContractHarness>): void {
  describe(`shell contract: ${name}`, () => {
    let h: ContractHarness;
    let dir: string;

    before(async () => {
      h = await start();
      dir = await mkdtemp(path.join(tmpdir(), "komadirector-contract-"));
    });
    after(async () => {
      await h?.close();
      if (dir) await rm(dir, { recursive: true, force: true });
    });

    async function ok<K extends CommandName>(command: K, args: Json = null): Promise<z.output<(typeof commands)[K]["result"]>> {
      const result = await h.invoke(command, args);
      assert.ok(result.ok, `${command} failed: ${JSON.stringify(result)}`);
      return commands[command].result.parse(result.value) as z.output<(typeof commands)[K]["result"]>;
    }
    async function fails(command: string, args: Json, type: string): Promise<void> {
      const result = await h.invoke(command, args);
      assert.ok(!result.ok, `${command} should fail with ${type}`);
      assert.equal(result.error.type, type, result.error.message);
    }
    function parsed(event: EventName, payloads: Json[]): unknown[] {
      return payloads.map((p) => events[event].parse(p));
    }

    test("app.info names this shell", async () => {
      const info = await ok("app.info");
      assert.equal(info.shell, h.kind);
      assert.ok(info.version.length > 0);
    });

    test("unknown commands and bad arguments are typed errors", async () => {
      await fails("no.such.command", null, "UnknownCommand");
      await fails("window.setTitle", { title: 42 }, "InvalidArgs");
      await fails("window.setTitle", null, "InvalidArgs");
      await fails("window.setTheme", { theme: "sepia" }, "InvalidArgs");
      await fails("window.setTheme", null, "InvalidArgs");
      await fails("menu.setDisabled", { commands: ["no.such.item"] }, "InvalidArgs");
      await fails("window.closeAnswer", { request: 1, project: null }, "InvalidArgs");
      await fails("path.reveal", { path: "relative/file.txt" }, "InvalidArgs");
      await fails("path.open", { path: "relative/file.txt" }, "InvalidArgs");
      await fails("dialog.open", { kind: "folder" }, "InvalidArgs");
    });

    test("every contract command is handled", async () => {
      // Each command answers with a result or a typed error, never UnknownCommand.
      for (const command of COMMAND_NAMES) {
        if (command === "core.restart" || command === "window.close" || command === "update.apply" || command.startsWith("dialog.")) continue;
        const args: Json =
          command === "path.reveal" || command === "path.open"
            ? { path: dir }
            : command === "window.setTitle"
              ? { title: "x" }
              : command === "window.setTheme"
                ? { theme: "system" }
                : null;
        const result = await h.invoke(command, args);
        if (!result.ok) assert.notEqual(result.error.type, "UnknownCommand", command);
      }
    });

    test("core: ready with an endpoint that answers, restart gives a new one", async () => {
      const recorder = await h.record("core.status");
      const first = await until(() => ok("core.status"), (s) => s.state !== "starting", "the core to start");
      assert.equal(first.state, "ready", first.message ?? "");
      assert.ok(first.endpoint);
      const health = await fetch(`${first.endpoint.baseUrl}/health`, { headers: { Authorization: `Bearer ${first.endpoint.token}` } });
      assert.equal(health.status, 200);

      const second = await ok("core.restart");
      assert.equal(second.state, "ready", second.message ?? "");
      assert.ok(second.endpoint);
      assert.notEqual(second.endpoint.token, first.endpoint.token);
      assert.deepEqual(await ok("core.status"), second);
      const again = await fetch(`${second.endpoint.baseUrl}/health`, { headers: { Authorization: `Bearer ${second.endpoint.token}` } });
      assert.equal(again.status, 200);

      const states = await until(
        async () => (parsed("core.status", await recorder.payloads()) as { state: string }[]).map((s) => s.state),
        (s) => s.at(-1) === "ready" && s.includes("starting"),
        "core.status events",
      );
      assert.deepEqual(states.slice(-2), ["starting", "ready"]);
      await recorder.stop();
    });

    test("secrets: set, status and clear; they reach the core, also after a restart; no value comes back", async () => {
      const status = await ok("secrets.status");
      assert.deepEqual(Object.keys(status.secrets).sort(), [...SecretName.options].sort());
      for (const name of SecretName.options) assert.equal(status.secrets[name].set, false, name);
      const name = "KOMADIRECTOR_COMFYUI_TOKEN";
      const value = `contract-secret-${Math.random().toString(36).slice(2)}`;
      // Invalid arguments are refused without echoing the value.
      for (const bad of [{ name: "OPENAI_API_KEY", value }, { name, value: `x\n${value}` }, { name, value: "  " }]) {
        const result = await h.invoke("secrets.set", bad);
        assert.ok(!result.ok && result.error.type === "InvalidArgs", JSON.stringify(bad.name));
        assert.ok(!JSON.stringify(result).includes(value));
      }
      if (!status.available) {
        // No encrypted storage: refuse instead of storing plain text.
        await fails("secrets.set", { name, value }, "NotSupported");
        assert.equal((await ok("secrets.status")).secrets[name].set, false);
        return;
      }

      // The core's view of the secret (`env` when the test runs with it set, which wins).
      const source = async (): Promise<string> => {
        const s = await until(() => ok("core.status"), (c) => c.state !== "starting", "the core to start");
        assert.ok(s.endpoint, s.message ?? "no core");
        const response = await fetch(`${s.endpoint.baseUrl}/connections`, { headers: { Authorization: `Bearer ${s.endpoint.token}` } });
        assert.equal(response.status, 200);
        const text = await response.text();
        assert.ok(!text.includes(value), "GET /connections returned the value");
        return (JSON.parse(text) as { secrets: Record<string, { source: string }> }).secrets[name]!.source;
      };
      const expected = (stored: boolean): string => (process.env[name] ? "env" : stored ? "stored" : "none");

      const set = await ok("secrets.set", { name, value: `  ${value} ` });
      assert.equal(set.secrets[name].set, true);
      assert.equal(set.secrets.GEMINI_API_KEY.set, false);
      assert.deepEqual(await ok("secrets.status"), set);
      assert.equal(await source(), expected(true));
      // No command answers with the value.
      for (const command of COMMAND_NAMES) {
        if (command === "core.restart" || command === "window.close" || !commands[command].args.safeParse(null).success) continue;
        assert.ok(!JSON.stringify(await h.invoke(command, null)).includes(value), command);
      }

      // A new core gets the stored secret before it is reported ready.
      assert.equal((await ok("core.restart")).state, "ready");
      assert.equal(await source(), expected(true));

      const cleared = await ok("secrets.clear", { name });
      assert.equal(cleared.secrets[name].set, false);
      assert.equal(await source(), expected(false));
      assert.deepEqual(await ok("secrets.clear", { name }), cleared);
    });

    test("dialog.open returns the chosen paths, or none when cancelled", async () => {
      const chosen = [path.join(dir, "a.png"), path.join(dir, "b.png")];
      await h.stubOpenDialog(chosen);
      assert.deepEqual(await ok("dialog.open", { kind: "file", multiple: true, filters: [{ name: "Images", extensions: ["png"] }] }), {
        paths: chosen,
      });
      await h.stubOpenDialog(null);
      assert.deepEqual(await ok("dialog.open", { kind: "directory" }), { paths: [] });
    });

    test("dialog.save returns the chosen path, or null when cancelled", async () => {
      const chosen = path.join(dir, "project");
      await h.stubSaveDialog(chosen);
      assert.deepEqual(await ok("dialog.save", { title: "New project", defaultPath: dir }), { path: chosen });
      await h.stubSaveDialog(null);
      assert.deepEqual(await ok("dialog.save", {}), { path: null });
      await h.stubSaveDialog(chosen);
      assert.deepEqual(await ok("dialog.save", { defaultPath: dir, defaultName: "ep01.mp4" }), { path: chosen });
      await fails("dialog.save", { defaultName: "videos/ep01.mp4" }, "InvalidArgs");
    });

    test("path.reveal hands the path to the file manager", async () => {
      const file = path.join(dir, "reveal.txt");
      await writeFile(file, "x");
      assert.equal(await ok("path.reveal", { path: file }), null);
      assert.ok((await h.revealed()).includes(file));
    });

    test("path.open hands the file to its default app", async () => {
      const file = path.join(dir, "open.txt");
      await writeFile(file, "x");
      assert.equal(await ok("path.open", { path: file }), null);
      assert.ok((await h.opened()).includes(file));
    });

    test("window.setTitle sets the window title", async () => {
      assert.equal(await ok("window.setTitle", { title: "story.cutproj — KomaDirector" }), null);
      assert.equal(await h.windowTitle(), "story.cutproj — KomaDirector");
    });

    test("window.closeAnswer with no close under way is taken and does nothing", async () => {
      assert.equal(await ok("window.closeAnswer", { request: 0, proceed: true, project: null }), null);
      assert.equal(await ok("window.closeAnswer", { request: 0, proceed: true }), null, "the project may be unknown");
      assert.equal(await ok("window.setTitle", { title: "still open" }), null);
    });

    test("window.setTheme sets the native theme", async () => {
      for (const theme of ["dark", "light", "system"] as const) {
        assert.equal(await ok("window.setTheme", { theme }), null);
        assert.equal(await h.windowTheme(), theme);
      }
    });

    test("update status is queryable; update.apply needs a downloaded update", async () => {
      const status = await ok("update.check");
      assert.deepEqual(await ok("update.status"), status);
      if (status.state === "unsupported") await fails("update.download", null, "NotSupported");
      if (status.state !== "downloaded") await fails("update.apply", { hasUnsavedChanges: false }, "NotSupported");
    });

    test("file.drop reports absolute paths of dropped files", async () => {
      const files = [path.join(dir, "drop1.png"), path.join(dir, "drop2.png")];
      for (const f of files) await writeFile(f, "x");
      const recorder = await h.record("file.drop");
      await h.dropFiles(files);
      const payloads = await until(() => recorder.payloads(), (p) => p.length > 0, "file.drop");
      assert.deepEqual(parsed("file.drop", payloads), [{ paths: files }]);
      await recorder.stop();
    });

    test("menu.command reports the clicked item; unsubscribing stops delivery", async () => {
      const recorder = await h.record("menu.command");
      await h.clickMenu("project.open");
      await h.clickMenu("workspace.timeline");
      const payloads = await until(() => recorder.payloads(), (p) => p.length >= 2, "menu.command");
      const events = parsed("menu.command", payloads) as { command: string; opening?: string }[];
      assert.deepEqual(events.map((e) => e.command), ["project.open", "workspace.timeline"]);
      // A shell with a core names the opening it announced when the item was clicked; a mock may not.
      for (const e of events) assert.ok(e.opening === undefined || typeof e.opening === "string");
      await recorder.stop();
      const late = await h.record("menu.command");
      await late.stop();
      await h.clickMenu("help.about");
      await new Promise((r) => setTimeout(r, 200));
      assert.deepEqual(await late.payloads(), []);
    });

    test("menu.setDisabled disables exactly the named items", async () => {
      assert.equal(await ok("menu.setDisabled", { commands: ["project.save", "project.saveAs"] }), null);
      assert.deepEqual(await h.disabledMenu(), ["project.save", "project.saveAs"]);
      // Each call replaces the last one: what is not named is enabled again.
      assert.equal(await ok("menu.setDisabled", { commands: ["project.saveAs"] }), null);
      assert.deepEqual(await h.disabledMenu(), ["project.saveAs"]);
      assert.equal(await ok("menu.setDisabled", { commands: [] }), null);
      assert.deepEqual(await h.disabledMenu(), []);
    });

    test("log: log.write takes a typed record, rejects bad arguments; log.mode answers; log.openFolder opens the log folder", async () => {
      const event = "project.command-failed";
      assert.equal(await ok("log.write", { level: "info", event }), null);
      assert.equal(await ok("log.write", { level: "error", event, error: "TypeError", module: "contract/suite", message: "x", project: "p", job: "j1" }), null);
      assert.equal(await ok("log.write", { level: "info", event: "project.command-not-run", command: "project.close", reason: "busy" }), null);
      await fails("log.write", { level: "info", event, command: "free text command" }, "InvalidArgs");
      await fails("log.write", { level: "info", event, reason: "free text reason" }, "InvalidArgs");
      await fails("log.write", { level: "verbose", event }, "InvalidArgs");
      await fails("log.write", { level: "info", module: "contract/suite", message: "no event" }, "InvalidArgs");
      await fails("log.write", { level: "info", event: "free text event" }, "InvalidArgs");
      await fails("log.write", { level: "info", event, error: "C:\\Users\\x" }, "InvalidArgs");
      await fails("log.write", { level: "info", event, module: "has spaces" }, "InvalidArgs");
      await fails("log.write", { level: "info", event, message: "x".repeat(8001) }, "InvalidArgs");
      await fails("log.write", null, "InvalidArgs");
      assert.equal(typeof ((await ok("log.mode")) as { diagnostic: unknown }).diagnostic, "boolean");
      const before = (await h.opened()).length;
      assert.equal(await ok("log.openFolder"), null);
      const opened = await h.opened();
      assert.equal(opened.length, before + 1);
      assert.match(opened.at(-1)!, /logs$/);
    });

    test("every menu command can be clicked", async () => {
      const recorder = await h.record("menu.command");
      for (const command of MenuCommand.options) await h.clickMenu(command);
      const payloads = await until(() => recorder.payloads(), (p) => p.length >= MenuCommand.options.length, "menu.command");
      assert.deepEqual(
        parsed("menu.command", payloads).map((p) => (p as { command: string }).command),
        MenuCommand.options,
      );
      await recorder.stop();
    });
  });
}
