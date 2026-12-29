// The app settings dialog's pure helpers: secret states, service plugins, connection checks,
// changed values, agent states, and default plugins per role (with the fallback to Auto).
import assert from "node:assert/strict";
import { test } from "node:test";
import type { Plugin } from "../../src/plugins/model.ts";
import {
  AGENTS, BUILTIN_PLUGIN_ORDER, COMFYUI_TOKEN, type ConnectionsView, DEFAULT_PLUGIN_ROLES, GEMINI_KEY, SERVICES, agentState,
  assistantAgents, commandParts, connectionChanges, selectedAgent, defaultPluginKey, defaultPluginStatus, describeCheck, fieldText, isDefaultPluginId, secretState,
  servicePlugins,
} from "../../src/settings/model.ts";
import { preferredPlugin, routedEngine } from "../../src/workspaces/fill/model.ts";
import { defaultRenderPlugin } from "../../src/workspaces/timeline/export.ts";

const mk = (id: string, role: Plugin["role"], unavailableReason: string | null = null, origin = "folder") =>
  ({ id, role, unavailableReason, origin, capabilities: [] as string[] }) as Plugin;

const value = (source: "env" | "stored" | "none", v: string | null, effective = v) =>
  ({ env: "X", value: v, effective, source });

function view(overrides: Partial<ConnectionsView> = {}): ConnectionsView {
  return {
    comfyuiUrl: value("none", null),
    comfyuiPacksDir: value("none", null),
    acpAgentCommand: value("none", null),
    secrets: { [GEMINI_KEY]: { set: false, source: "none" }, [COMFYUI_TOKEN]: { set: false, source: "none" } },
    ...overrides,
  };
}

test("secretState: a store the shell cannot read is unavailable, not \"not set\"", () => {
  const none = { secrets: { [GEMINI_KEY]: { set: false, source: "none" } } } as unknown as Parameters<typeof secretState>[1];
  const stored = { secrets: { [GEMINI_KEY]: { set: true, source: "stored" } } } as unknown as Parameters<typeof secretState>[1];
  const env = { secrets: { [GEMINI_KEY]: { set: true, source: "env" } } } as unknown as Parameters<typeof secretState>[1];
  assert.deepEqual(secretState(GEMINI_KEY, none, undefined, true), { kind: "unavailable" });
  assert.deepEqual(secretState(GEMINI_KEY, none, false, true), { kind: "none" });
  assert.deepEqual(secretState(GEMINI_KEY, stored, undefined, true), { kind: "stored" });
  assert.deepEqual(secretState(GEMINI_KEY, env, undefined, true), { kind: "env", env: GEMINI_KEY });
});

test("secretState: a real environment variable wins, else the shell's store says whether one is set", () => {
  const env = view({ secrets: { [GEMINI_KEY]: { set: true, source: "env" }, [COMFYUI_TOKEN]: { set: false, source: "none" } } });
  assert.deepEqual(secretState(GEMINI_KEY, env, true), { kind: "env", env: GEMINI_KEY });
  assert.deepEqual(secretState(COMFYUI_TOKEN, env, true), { kind: "stored" });
  assert.deepEqual(secretState(COMFYUI_TOKEN, env, false), { kind: "none" });
  // Before the shell answered, the core's view decides.
  const stored = view({ secrets: { [GEMINI_KEY]: { set: true, source: "stored" }, [COMFYUI_TOKEN]: { set: false, source: "none" } } });
  assert.deepEqual(secretState(GEMINI_KEY, stored, undefined), { kind: "stored" });
  assert.deepEqual(secretState(GEMINI_KEY, undefined, undefined), { kind: "none" });
});

test("servicePlugins finds a service's plugins by distribution or by id", () => {
  const gemini = SERVICES.find((s) => s.id === "gemini")!;
  const comfy = SERVICES.find((s) => s.id === "comfyui")!;
  const plugins = [
    mk("generate.gemini", "generate", null, "komadirector-gemini:gemini"),
    mk("prompt.gemini-steps", "prompt", "no key", "komadirector-gemini:gemini"),
    mk("generate.comfyui-t2i", "generate", null, "komadirector_comfyui:comfyui"),
    mk("generate.my-pack", "generate", null, "komadirector-comfyui:comfyui"),
    mk("generate.fake-blend", "generate", null, "komadirector-fake:fake"),
  ];
  assert.deepEqual(servicePlugins(plugins, gemini).map((p) => p.id), ["generate.gemini", "prompt.gemini-steps"]);
  assert.deepEqual(servicePlugins(plugins, comfy).map((p) => p.id), ["generate.comfyui-t2i", "generate.my-pack"]);
});

test("describeCheck lists the plugins when all are ok and names the first problem otherwise", () => {
  assert.deepEqual(describeCheck([["a", { status: "ok" }], ["b", { status: "ok" }]]), { ok: true, text: "OK — a, b" });
  assert.deepEqual(
    describeCheck([["a", { status: "ok" }], ["b", { status: "unavailable", message: "no key" }], ["c", { status: "error", message: "x" }]]),
    { ok: false, text: "Not available — b: no key (and 1 more)" },
  );
  assert.equal(describeCheck([]).ok, false);
});

test("fieldText and connectionChanges: env-locked values are shown, never sent; empty clears", () => {
  const saved = view({ comfyuiUrl: value("env", null, "http://env:1"), comfyuiPacksDir: value("stored", "C:/packs") });
  assert.equal(fieldText(saved.comfyuiUrl), "http://env:1");
  assert.equal(fieldText(saved.comfyuiPacksDir), "C:/packs");
  assert.deepEqual(connectionChanges(saved, { comfyuiUrl: "http://other:2", comfyuiPacksDir: " C:/packs " }), {});
  assert.deepEqual(connectionChanges(saved, { comfyuiPacksDir: "" }), { comfyuiPacksDir: null });
  assert.deepEqual(connectionChanges(view(), { acpAgentCommand: '["agent","acp"]' }), { acpAgentCommand: '["agent","acp"]' });
});

test("agentState: not installed, command found, or the plugin's reason", () => {
  assert.deepEqual(agentState(undefined), { ok: false, text: "Plugin not installed" });
  assert.deepEqual(agentState(mk("prompt.acp-agy", "prompt")), { ok: true, text: "Command found" });
  assert.deepEqual(agentState(mk("prompt.acp-codex", "prompt", "Agent command not found: npx")), { ok: false, text: "Agent command not found: npx" });
});

test("default plugins: keys per role, stored values, and Auto as the fallback", () => {
  assert.deepEqual(DEFAULT_PLUGIN_ROLES, ["segment", "preprocess", "prompt", "generate", "evaluate", "motion", "upscale", "render"]);
  assert.equal(defaultPluginKey("generate"), "plugins.default.generate");
  assert.ok(isDefaultPluginId(null) && isDefaultPluginId("generate.x"));
  assert.ok(!isDefaultPluginId("") && !isDefaultPluginId(3) && !isDefaultPluginId(["a"]));

  const plugins = [mk("segment.opencv", "segment"), mk("segment.fake-gutters", "segment"), mk("segment.off", "segment", "offline")];
  assert.deepEqual(BUILTIN_PLUGIN_ORDER.segment, ["segment.opencv", "segment.fake-gutters"]);
  const auto = defaultPluginStatus(plugins, "segment", null);
  assert.equal(auto.kind, "auto");
  assert.equal(auto.kind === "auto" ? auto.plugin?.id : null, "segment.opencv");
  const ready = defaultPluginStatus(plugins, "segment", "segment.fake-gutters");
  assert.equal(ready.kind === "ready" ? ready.plugin.id : null, "segment.fake-gutters");
  const off = defaultPluginStatus(plugins, "segment", "segment.off");
  assert.deepEqual(off.kind === "unavailable" ? [off.reason, off.fallback?.id] : null, ["segment.off: offline", "segment.opencv"]);
  const gone = defaultPluginStatus(plugins, "segment", "segment.removed");
  assert.deepEqual(gone.kind === "unavailable" ? [gone.reason, gone.fallback?.id] : null, ["segment.removed is not installed", "segment.opencv"]);
  // A plugin of another role is not a default for this one.
  assert.equal(defaultPluginStatus([...plugins, mk("prompt.x", "prompt")], "segment", "prompt.x").kind, "unavailable");
});

test("preferredPlugin, routedEngine and defaultRenderPlugin use the default only when it is ready", () => {
  const plugins = [mk("generate.fake-blend", "generate"), mk("generate.gemini", "generate"), mk("generate.off", "generate", "offline")];
  assert.equal(preferredPlugin(plugins, "generate", ["generate.fake-blend"], "generate.gemini")?.id, "generate.gemini");
  assert.equal(preferredPlugin(plugins, "generate", ["generate.fake-blend"], "generate.off")?.id, "generate.fake-blend");
  assert.equal(preferredPlugin(plugins, "generate", ["generate.fake-blend"], "generate.missing")?.id, "generate.fake-blend");
  assert.equal(preferredPlugin(plugins, "prompt", [], "generate.gemini"), null);
  // The author's per-gap choice still wins over the default.
  assert.equal(routedEngine(plugins, "generate.fake-blend", [], "generate.gemini")?.id, "generate.fake-blend");
  assert.equal(routedEngine(plugins, undefined, ["generate.fake-blend"], "generate.gemini")?.id, "generate.gemini");
  const render = [mk("render.webcodecs", "render"), mk("render.fake-gif", "render")];
  assert.equal(defaultRenderPlugin(render, "render.fake-gif")?.id, "render.fake-gif");
  assert.equal(defaultRenderPlugin(render, null)?.id, "render.webcodecs");
});

test("commandParts: a JSON array or one command line; anything else is empty", () => {
  assert.deepEqual(commandParts('["C:/tools/my agent.exe", "acp"]'), ["C:/tools/my agent.exe", "acp"]);
  assert.deepEqual(commandParts("npx -y @scope/agent-acp"), ["npx", "-y", "@scope/agent-acp"]);
  assert.deepEqual(commandParts('"C:\\Program Files\\agent.exe" --acp'), ["C:\\Program Files\\agent.exe", "--acp"]);
  assert.deepEqual(commandParts('["agent", ""]'), []);
  assert.deepEqual(commandParts("[not json"), []);
  assert.deepEqual(commandParts("   "), []);
});

test("assistantAgents: the Agents section's list; built-ins ready by their plugin, custom by its command", () => {
  const plugins = [mk("prompt.acp-agy", "prompt", "Agent command not found: agy"), mk("prompt.acp-codex", "prompt")];
  const none = assistantAgents(plugins, view());
  assert.deepEqual(none.map((a) => a.id), AGENTS.map((a) => a.pluginId));
  assert.deepEqual(none.map((a) => [a.ready, a.reason]), [
    [false, "Agent command not found: agy"],
    [false, "Plugin not installed"],
    [true, ""],
    [false, "No command set"],
  ]);
  assert.deepEqual(none[2]!.command, ["npx", "-y", "@agentclientprotocol/codex-acp"]);
  const custom = assistantAgents([], view({ acpAgentCommand: value("env", null, '["my-agent", "acp"]') }));
  assert.deepEqual(custom[3], { id: "prompt.acp-custom", label: "Custom command", command: ["my-agent", "acp"], ready: true, reason: "" });

  // The saved choice while it is ready, else the first ready agent, else none.
  assert.equal(selectedAgent(none, null)?.id, "prompt.acp-codex");
  assert.equal(selectedAgent(none, "prompt.acp-agy")?.id, "prompt.acp-codex");
  assert.equal(selectedAgent(custom, "prompt.acp-custom")?.id, "prompt.acp-custom");
  assert.equal(selectedAgent(assistantAgents([], view()), "prompt.acp-custom"), null);
});
