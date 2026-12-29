/**
 * Pure formatting helpers for workflow-edit approval cards in the Assistant dock.
 * Everything rendered here comes from the core-computed `WorkflowApprovalView`, never LLM prose, except
 * `workflowAgentText`, which the card labels as the agent's.
 */
import type { Schema } from "@komadirector/core-client";

export type WorkflowApproval = Schema<"WorkflowApprovalView">;
export type WorkflowNodeSafety = Schema<"WorkflowNodeSafety">;

export function workflowApprovalHeading(approval: WorkflowApproval): string {
  if (approval.action === "create") {
    return `Create workflow pack ${approval.targetPackId}`;
  }
  if (approval.action === "revert") {
    return approval.revisionId
      ? `Revert ${approval.pluginId} to ${approval.revisionId}`
      : `Revert ${approval.pluginId} to base pack`;
  }
  return `Edit workflow ${approval.targetPackId}`;
}

export function workflowValidationStatus(approval: WorkflowApproval): { kind: "ok" | "offline"; label: string } {
  if (approval.liveChecked) {
    return { kind: "ok", label: "Validated against server" };
  }
  return {
    kind: "offline",
    label: approval.liveSkippedReason
      ? `Offline check only (${approval.liveSkippedReason})`
      : "Offline check only — server unreachable",
  };
}

/** What the agent itself says about the change, as [label, text]; empty when it says nothing. */
export function workflowAgentText(approval: WorkflowApproval): [string, string][] {
  const said: [string, string | null][] = [
    ["Note", approval.note],
    ["Based on", approval.basePluginId],
    ["Provider", approval.providerPluginId],
  ];
  return said.filter((entry): entry is [string, string] => Boolean(entry[1]));
}

export function customNodeBadgeLabel(node: WorkflowNodeSafety): string {
  return node.package ? `${node.classType} (${node.package})` : node.classType;
}

export function workflowRawDiffJson(approval: WorkflowApproval): string {
  return JSON.stringify(
    {
      action: approval.action,
      pluginId: approval.pluginId,
      targetPackId: approval.targetPackId,
      ...(approval.revisionId ? { revisionId: approval.revisionId } : {}),
      workflowHash: approval.workflowHash,
      mappingHash: approval.mappingHash,
      beforeWorkflowHash: approval.beforeWorkflowHash,
      beforeMappingHash: approval.beforeMappingHash,
      changes: approval.diff.changes,
    },
    null,
    2,
  );
}
