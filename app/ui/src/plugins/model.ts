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

/**
 * What a place says when it has no plugin to offer. Only the list of plugins can tell that none is installed.
 *
 * @param list - The read of the list (`usePlugins`).
 * @param none - The text for a list that is there and has no plugin for this place.
 * @returns `none` once the list is there, else that it is still loading or could not be read.
 */
export function missingPluginText(list: { data: unknown; error: unknown }, none: string): string {
  if (list.data !== undefined) return none;
  return list.error ? "The list of plugins could not be read." : "Loading plugins…";
}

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
