/**
 * Pure helpers for workflow-pack revision display, revert targets and settings-schema refresh.
 */
import type { Schema } from "@komadirector/core-client";
import type { Plugin } from "../../plugins/model.ts";

export type WorkflowPackRead = Schema<"WorkflowPackRead">;

export interface RevertTarget {
  /** Revision id to restore, or `null` to deactivate the project-local override and fall back to base. */
  id: string | null;
  label: string;
}

export function workflowRevisionLabel(
  pack: Pick<WorkflowPackRead, "origin" | "revision">,
  overridesBase: boolean,
): string {
  if (pack.origin === "project") {
    const base = overridesBase ? "Project override" : "Project workflow";
    return pack.revision ? `${base} · ${pack.revision}` : base;
  }
  if (pack.origin === "remote") {
    return pack.revision ? `Remote workflow · ${pack.revision}` : "Remote workflow";
  }
  if (pack.origin === "user") {
    return "User workflow";
  }
  return "Bundled workflow";
}

/**
 * Available revert destinations for a workflow pack, newest prior revision first, followed by
 * removing the project override / reverting a remote pack to its base.
 */
export function revertTargets(
  pack: Pick<WorkflowPackRead, "origin" | "revision" | "revisions">,
  overridesBase: boolean,
): RevertTarget[] {
  const isEdited = pack.origin === "project" || (pack.origin === "remote" && pack.revision !== null);
  if (!isEdited) return [];
  const targets: RevertTarget[] = [];
  for (const rev of [...pack.revisions].reverse()) {
    if (rev.id === pack.revision) continue;
    targets.push({
      id: rev.id,
      label: rev.note ? `${rev.id} — ${rev.note}` : rev.id,
    });
  }
  targets.push({
    id: null,
    label: overridesBase ? "Base pack (remove override)" : "Deactivate project pack",
  });
  return targets;
}

/**
 * Fingerprint of a plugin's settings schema and defaults. Changes when `plugins.changed` reloads
 * an edited or reverted workflow pack with new parameters or defaults.
 */
export function settingsSchemaSignature(
  plugin: Pick<Plugin, "id" | "version" | "settingsSchema" | "defaultSettings">,
): string {
  return JSON.stringify([plugin.id, plugin.version, plugin.settingsSchema, plugin.defaultSettings]);
}
