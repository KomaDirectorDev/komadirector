/**
 * Pure helpers for the received project-local workflow pack trust confirmation UI.
 */
import type { Schema } from "@komadirector/core-client";

export type ProjectPluginTrustView = Schema<"ProjectPluginTrustView">;
export type WorkflowSafetyReport = Schema<"WorkflowSafetyReport">;

export function shortHash(hash: string): string {
  return hash.length > 12 ? hash.slice(0, 12) : hash;
}

export function trustSafetyStatus(
  safety: Pick<WorkflowSafetyReport, "ok" | "blockedNodes" | "customNodes">,
): "blocked" | "custom" | "builtin" {
  if (!safety.ok || safety.blockedNodes.length > 0) return "blocked";
  if (safety.customNodes.length > 0) return "custom";
  return "builtin";
}

/** Whether two views are of exactly the same pack: what the user saw of one holds for the other. */
export function samePack(
  a: Pick<ProjectPluginTrustView, "workflowHash" | "mappingHash">,
  b: Pick<ProjectPluginTrustView, "workflowHash" | "mappingHash">,
): boolean {
  return a.workflowHash === b.workflowHash && a.mappingHash === b.mappingHash;
}

export function canConfirmTrust(view: Pick<ProjectPluginTrustView, "trusted" | "safety">): boolean {
  return !view.trusted && view.safety.ok;
}
