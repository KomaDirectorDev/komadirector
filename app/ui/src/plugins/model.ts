/** Plugin status as the top bar and the plugin panel show it. */
import type { Schema } from "@komadirector/core-client";

export type PluginsView = Schema<"PluginsView">;
export type Plugin = Schema<"PluginView">;

export type PluginState = "ready" | "offline";

/**
 * A plugin that cannot run right now is offline: a process or remote plugin the core cannot reach, or an
 * in-process plugin whose health check failed (a missing key, a stopped server). The rest are ready.
 */
export const pluginState = (plugin: Plugin): PluginState => (plugin.unavailableReason === null ? "ready" : "offline");

export interface PluginCounts {
  ready: number;
  offline: number;
  /** Plugins that failed to load at all. */
  broken: number;
}

export function countPlugins(view: PluginsView): PluginCounts {
  let ready = 0;
  let offline = 0;
  for (const p of view.plugins) {
    if (pluginState(p) === "ready") ready++;
    else offline++;
  }
  return { ready, offline, broken: view.problems.length };
}
