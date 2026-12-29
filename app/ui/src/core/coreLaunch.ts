/**
 * What the page keeps of a core belongs to one launch of it, never to its address: the next core can get
 * the port of one that died, and must not inherit what was read from that one, nor get its late answers.
 *
 * Everything kept per core is kept under `coreKey`. Nothing has to be dropped at the right moment then: what the
 * dead core still answers is stored under its own key, where nobody looks, and goes with the query cache's own
 * cleaning up. This is what already happened when the next core had another port.
 */
import type { CoreClient } from "@komadirector/core-client";

declare const launch: unique symbol;
/** The name of one core launch. A type of its own, so that an address does not compile in its place. */
export type CoreKey = string & { readonly [launch]: true };

const names = new WeakMap<CoreClient, CoreKey>();
let launches = 0;

/**
 * The launch `client` talks to. `useCore` makes one client per launch and keeps it while the event connection comes
 * and goes, so a mere reconnect keeps the name. It is a plain count: not made from the core's token, safe to log.
 */
export function coreKey(client: CoreClient): CoreKey {
  let name = names.get(client);
  if (name === undefined) names.set(client, (name = `launch-${(launches += 1)}` as CoreKey));
  return name;
}

declare const setting: unique symbol;
/** The name of one setting of one core launch. Only `settingKeyOf` makes one, so a key by address does not compile. */
export type SettingKey = string & { readonly [setting]: true };

/** What the writes of the setting `key` to the launch `core` are kept under, so none waits for one of another core. */
export function settingKeyOf(core: CoreKey, key: string): SettingKey {
  return `${core}\0${key}` as SettingKey;
}

/** The query keys, each under its core launch. */
export const keys = {
  project: (core: CoreKey) => ["core", core, "project"] as const,
  keptUntitled: (core: CoreKey) => ["core", core, "untitled-kept"] as const,
  settings: (core: CoreKey) => ["core", core, "settings"] as const,
  jobs: (core: CoreKey) => ["core", core, "jobs"] as const,
  renderRuns: (core: CoreKey) => ["core", core, "runs", "render"] as const,
  plugins: (core: CoreKey) => ["core", core, "plugins"] as const,
  connections: (core: CoreKey) => ["core", core, "connections"] as const,
  assistant: (core: CoreKey) => ["core", core, "assistant"] as const,
  assistantThreads: (core: CoreKey) => ["core", core, "assistant", "threads"] as const,
  assistantThread: (core: CoreKey, id: string) => ["core", core, "assistant", "threads", id] as const,
  evaluations: (core: CoreKey) => ["core", core, "evaluations"] as const,
  gapEvaluations: (core: CoreKey, after: string, before: string) => ["core", core, "evaluations", after, before] as const,
  workflows: (core: CoreKey) => ["core", core, "workflows"] as const,
  workflow: (core: CoreKey, pluginId: string) => ["core", core, "workflows", pluginId] as const,
  pluginTrustAll: (core: CoreKey) => ["core", core, "plugin-trust"] as const,
  pluginTrust: (core: CoreKey, pluginId: string) => ["core", core, "plugin-trust", pluginId] as const,
};
