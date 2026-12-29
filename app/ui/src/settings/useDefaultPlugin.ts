import { useSetting } from "../core/queries.ts";
import { type Role, defaultPluginKey, isDefaultPluginId } from "./model.ts";

/**
 * The user's default plugin for a role (Settings → Default plugins), or `null` for Auto. An app
 * (user) setting, never a project value. Callers pass it to `preferredPlugin`, which ignores it when the
 * plugin is gone or unavailable; a plugin the author picks in a workspace still wins over it.
 */
export function useDefaultPlugin(role: Role): string | null {
  const [value] = useSetting<string | null>(defaultPluginKey(role), null, isDefaultPluginId);
  return value;
}
