import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  type WorkflowApproval,
  customNodeBadgeLabel,
  workflowAgentText,
  workflowApprovalHeading,
  workflowRawDiffJson,
  workflowValidationStatus,
} from "../../src/assistant/workflow-approval.ts";
import { canConfirmTrust, samePack, shortHash, trustSafetyStatus } from "../../src/plugins/trust-model.ts";
import {
  revertTargets,
  settingsSchemaSignature,
  workflowRevisionLabel,
} from "../../src/workspaces/fill/workflow-model.ts";

function makeApproval(overrides: Partial<WorkflowApproval> = {}): WorkflowApproval {
  return {
    action: "apply",
    pluginId: "generate.comfyui-i2i",
    targetPackId: "generate.comfyui-i2i",
    liveChecked: true,
    liveSkippedReason: null,
    usesOnlyBuiltinNodes: true,
    addsUnknownLicenceModel: false,
    modelLicence: {
      status: "declared",
      name: "Apache-2.0",
      url: null,
      nonCommercial: false,
      noServiceUse: false,
      attributionRequired: false,
      notes: "",
    },
    diff: {
      summary: "1 node added",
      lines: ["Added node 16: Canny"],
      changes: [
        {
          section: "nodes",
          action: "added",
          subject: "16",
          text: "Added node 16: Canny",
          before: null,
          after: { class_type: "Canny" },
        },
      ],
      changesModels: false,
    },
    customNodes: [],
    blockedNodes: [],
    workflowHash: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    mappingHash: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    beforeWorkflowHash: "1111111111111111111111111111111111111111111111111111111111111111",
    beforeMappingHash: "2222222222222222222222222222222222222222222222222222222222222222",
    revisionId: null,
    note: "",
    basePluginId: null,
    providerPluginId: null,
    ...overrides,
  };
}

describe("workflow-approval helpers", () => {
  test("formats headings for apply, create and revert", () => {
    assert.equal(workflowApprovalHeading(makeApproval({ action: "apply" })), "Edit workflow generate.comfyui-i2i");
    assert.equal(
      workflowApprovalHeading(makeApproval({ action: "create", targetPackId: "generate.comfyui-lineart" })),
      "Create workflow pack generate.comfyui-lineart",
    );
    assert.equal(
      workflowApprovalHeading(makeApproval({ action: "revert", revisionId: "r0001" })),
      "Revert generate.comfyui-i2i to r0001",
    );
    assert.equal(
      workflowApprovalHeading(makeApproval({ action: "revert", revisionId: null })),
      "Revert generate.comfyui-i2i to base pack",
    );
  });

  test("keeps what the agent says apart, and shows nothing when it says nothing", () => {
    assert.deepEqual(workflowAgentText(makeApproval()), []);
    const said = makeApproval({ note: "Nothing changes", basePluginId: "generate.a", providerPluginId: "generate.b" });
    assert.deepEqual(workflowAgentText(said), [
      ["Note", "Nothing changes"],
      ["Based on", "generate.a"],
      ["Provider", "generate.b"],
    ]);
  });

  test("formats live and offline validation statuses", () => {
    assert.deepEqual(workflowValidationStatus(makeApproval({ liveChecked: true })), {
      kind: "ok",
      label: "Validated against server",
    });
    assert.deepEqual(
      workflowValidationStatus(makeApproval({ liveChecked: false, liveSkippedReason: "connection refused" })),
      { kind: "offline", label: "Offline check only (connection refused)" },
    );
    assert.deepEqual(workflowValidationStatus(makeApproval({ liveChecked: false, liveSkippedReason: null })), {
      kind: "offline",
      label: "Offline check only — server unreachable",
    });
  });

  test("formats custom node badge labels with or without package", () => {
    assert.equal(
      customNodeBadgeLabel({
        classType: "LineArtPreprocessor",
        tier: "custom",
        pythonModule: "custom_nodes.comfyui_controlnet_aux",
        package: "comfyui_controlnet_aux",
        reason: "",
      }),
      "LineArtPreprocessor (comfyui_controlnet_aux)",
    );
    assert.equal(
      customNodeBadgeLabel({
        classType: "CustomThing",
        tier: "custom",
        pythonModule: null,
        package: null,
        reason: "",
      }),
      "CustomThing",
    );
  });

  test("serialises raw JSON diff with hashes and structured changes", () => {
    const raw = JSON.parse(workflowRawDiffJson(makeApproval({ revisionId: "r0002" }))) as Record<string, unknown>;
    assert.equal(raw.action, "apply");
    assert.equal(raw.revisionId, "r0002");
    assert.equal(Array.isArray(raw.changes), true);
    assert.equal((raw.changes as unknown[]).length, 1);

    const noRev = JSON.parse(workflowRawDiffJson(makeApproval({ revisionId: null }))) as Record<string, unknown>;
    assert.equal("revisionId" in noRev, false);
  });
});

describe("fill workflow-model helpers", () => {
  test("formats workflow revision labels for every origin", () => {
    assert.equal(workflowRevisionLabel({ origin: "project", revision: "r0002" }, true), "Project override · r0002");
    assert.equal(workflowRevisionLabel({ origin: "project", revision: "r0001" }, false), "Project workflow · r0001");
    assert.equal(workflowRevisionLabel({ origin: "project", revision: null }, true), "Project override");
    assert.equal(workflowRevisionLabel({ origin: "project", revision: null }, false), "Project workflow");
    assert.equal(workflowRevisionLabel({ origin: "remote", revision: "r0001" }, false), "Remote workflow · r0001");
    assert.equal(workflowRevisionLabel({ origin: "remote", revision: null }, false), "Remote workflow");
    assert.equal(workflowRevisionLabel({ origin: "user", revision: null }, false), "User workflow");
    assert.equal(workflowRevisionLabel({ origin: "bundled", revision: null }, false), "Bundled workflow");
  });

  test("lists revert targets newest prior revision first, followed by base pack", () => {
    const targets = revertTargets(
      {
        origin: "project",
        revision: "r0002",
        revisions: [
          { id: "r0001", parent: null, createdAt: "2026-12-14T00:00:00Z", workflowHash: "h1", mappingHash: "m1", note: "Add Canny" },
          { id: "r0002", parent: "r0001", createdAt: "2026-12-14T00:01:00Z", workflowHash: "h2", mappingHash: "m2", note: "" },
        ],
      },
      true,
    );
    assert.deepEqual(targets, [
      { id: "r0001", label: "r0001 — Add Canny" },
      { id: null, label: "Base pack (remove override)" },
    ]);

    const projectOnly = revertTargets(
      {
        origin: "project",
        revision: "r0002",
        revisions: [
          { id: "r0001", parent: null, createdAt: "2026-12-14T00:00:00Z", workflowHash: "h1", mappingHash: "m1", note: "" },
          { id: "r0002", parent: "r0001", createdAt: "2026-12-14T00:01:00Z", workflowHash: "h2", mappingHash: "m2", note: "" },
        ],
      },
      false,
    );
    assert.deepEqual(projectOnly, [
      { id: "r0001", label: "r0001" },
      { id: null, label: "Deactivate project pack" },
    ]);

    assert.deepEqual(revertTargets({ origin: "bundled", revision: null, revisions: [] }, false), []);
    assert.deepEqual(
      revertTargets(
        {
          origin: "bundled",
          revision: null,
          revisions: [
            { id: "r0001", parent: null, createdAt: "2026-12-14T00:00:00Z", workflowHash: "h1", mappingHash: "m1", note: "old" },
          ],
        },
        false,
      ),
      [],
    );
    assert.deepEqual(revertTargets({ origin: "remote", revision: "r0001", revisions: [] }, false), [
      { id: null, label: "Deactivate project pack" },
    ]);
  });

  test("settingsSchemaSignature changes when schema or defaults change", () => {
    const base = {
      id: "generate.comfyui-i2i",
      version: "0.1.0",
      settingsSchema: { type: "object", properties: { denoise: { type: "number" } } },
      defaultSettings: { denoise: 0.7 },
    };
    const same = settingsSchemaSignature(base);
    assert.equal(same, settingsSchemaSignature({ ...base }));
    assert.notEqual(
      same,
      settingsSchemaSignature({ ...base, defaultSettings: { denoise: 0.5 } }),
    );
    assert.notEqual(
      same,
      settingsSchemaSignature({
        ...base,
        settingsSchema: { type: "object", properties: { denoise: { type: "number" }, canny: { type: "number" } } },
      }),
    );
  });
});

describe("trust-model helpers", () => {
  test("samePack compares both hashes", () => {
    const pack = { workflowHash: "w", mappingHash: "m" };
    assert.equal(samePack(pack, { ...pack }), true);
    assert.equal(samePack(pack, { ...pack, workflowHash: "other" }), false);
    assert.equal(samePack(pack, { ...pack, mappingHash: "other" }), false);
  });

  test("shortHash truncates long hashes and keeps short ones", () => {
    assert.equal(shortHash("0123456789abcdef"), "0123456789ab");
    assert.equal(shortHash("short"), "short");
  });

  test("trustSafetyStatus classifies blocked, custom and builtin packs", () => {
    assert.equal(trustSafetyStatus({ ok: true, blockedNodes: [], customNodes: [] }), "builtin");
    assert.equal(
      trustSafetyStatus({
        ok: true,
        blockedNodes: [],
        customNodes: [{ classType: "Foo", tier: "custom", pythonModule: null, package: "pkg", reason: "" }],
      }),
      "custom",
    );
    assert.equal(
      trustSafetyStatus({
        ok: false,
        blockedNodes: [{ classType: "Eval", tier: "blocked", pythonModule: null, package: null, reason: "exec" }],
        customNodes: [],
      }),
      "blocked",
    );
    assert.equal(trustSafetyStatus({ ok: false, blockedNodes: [], customNodes: [] }), "blocked");
  });

  test("canConfirmTrust allows only untrusted packs that pass safety", () => {
    assert.equal(
      canConfirmTrust({
        trusted: false,
        safety: {
          ok: true,
          liveChecked: true,
          liveSkippedReason: null,
          workflowHash: "a",
          mappingHash: "b",
          blockedNodes: [],
          customNodes: [],
          nodeCount: 2,
          models: [],
          modelLicence: { status: "unknown", name: null, url: null, nonCommercial: null, noServiceUse: null, attributionRequired: null, notes: "" },
          summary: "2 nodes",
          contents: [],
        },
      }),
      true,
    );
    assert.equal(
      canConfirmTrust({
        trusted: true,
        safety: {
          ok: true,
          liveChecked: true,
          liveSkippedReason: null,
          workflowHash: "a",
          mappingHash: "b",
          blockedNodes: [],
          customNodes: [],
          nodeCount: 2,
          models: [],
          modelLicence: { status: "unknown", name: null, url: null, nonCommercial: null, noServiceUse: null, attributionRequired: null, notes: "" },
          summary: "2 nodes",
          contents: [],
        },
      }),
      false,
    );
    assert.equal(
      canConfirmTrust({
        trusted: false,
        safety: {
          ok: false,
          liveChecked: true,
          liveSkippedReason: null,
          workflowHash: "a",
          mappingHash: "b",
          blockedNodes: [{ classType: "Bad", tier: "blocked", pythonModule: null, package: null, reason: "bad" }],
          customNodes: [],
          nodeCount: 2,
          models: [],
          modelLicence: { status: "unknown", name: null, url: null, nonCommercial: null, noServiceUse: null, attributionRequired: null, notes: "" },
          summary: "2 nodes",
          contents: [],
        },
      }),
      false,
    );
  });
});
