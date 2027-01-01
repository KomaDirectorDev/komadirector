"""ComfyUI implementation of the generic `WorkflowEditable` plugin protocol."""

from __future__ import annotations

import copy
import logging
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from komadirector.plugins import (
    ModelLicence,
    WorkflowBase,
    WorkflowBaseChangedError,
    WorkflowDiffChange,
    WorkflowDiffView,
    WorkflowEditError,
    WorkflowNodeSafety,
    WorkflowNodeSearchResult,
    WorkflowPackRead,
    WorkflowRevisionSummary,
    WorkflowSafetyReport,
    WorkflowValidationIssue,
    WorkflowValidationResult,
    WorkflowWriteResult,
)

from .catalog import fetch_object_info, search_nodes
from .diff import diff_packs, fmt, fmt_name
from .pack import MappingSpec, WorkflowPack, _parse_workflow_graph, _sha256_bytes
from .safety import NodeSafety, NodeTier, _denial, classify_nodes
from .store import (
    META_FILE_NAME,
    ProjectWorkflowStore,
    WorkflowStoreError,
    _serialize_json,
    slug_for_pack_id,
)
from .validate import IssueCode, validate_candidate_live

if TYPE_CHECKING:
    from .plugin import ComfyUIPlugin

log = logging.getLogger(__name__)

_WRITE_LOCK = threading.RLock()
"""Held from the base comparison through the write: compare-and-write is one step for every pack this
process stores (project folders and the server-mode in-memory revisions)."""

_GONE = ("", "")
"""A live base no caller can expect: the project override this instance was loaded from is gone."""


def _live_local(
    plugin: ComfyUIPlugin, store: ProjectWorkflowStore, slug: str, *, fallback: bool
) -> tuple[str, str] | None:
    """The live pack for `slug` in a project folder: the active override, else (with `fallback`) the
    pack the plugin runs when it is not itself a project override; None when there is none."""
    if (store.workflows_dir / slug / META_FILE_NAME).is_file() and store.load_meta(slug).active:
        live = store.load_pack(slug)
        return live.workflow_hash, live.mapping_hash
    if not fallback:
        return None
    if plugin.pack.origin == "project":
        return _GONE
    return plugin.pack.workflow_hash, plugin.pack.mapping_hash


def _check_base(expected: WorkflowBase | None, live: tuple[str, str] | None, what: str) -> None:
    """Refuse (before anything is written) when the live pack is not the base the caller expects."""
    if expected is None:
        return
    workflow_hash, mapping_hash = live if live is not None else (None, None)
    if not expected.matches(workflow_hash, mapping_hash):
        log.info("workflow %s refused: the pack is not the base the edit was validated against", what)
        if expected.absent:
            raise WorkflowBaseChangedError(f"a workflow pack with this id already exists; {what} refused")
        raise WorkflowBaseChangedError(
            f"the workflow pack changed since the edit was validated; validate it again ({what} refused)"
        )


def apply_workflow_ops(
    workflow: dict[str, Any],
    mapping: dict[str, Any],
    ops: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply structured patch operations to copies of `workflow` and `mapping`."""
    wf = copy.deepcopy(workflow)
    mp = copy.deepcopy(mapping)
    for idx, op_item in enumerate(ops):
        if not isinstance(op_item, dict):
            raise WorkflowEditError(f"op[{idx}] must be an object")
        op = op_item.get("op")
        if op == "add_node":
            node_id = str(op_item.get("node_id") or op_item.get("nodeId") or "").strip()
            class_type = str(op_item.get("class_type") or op_item.get("classType") or "").strip()
            if not node_id or not class_type:
                raise WorkflowEditError(f"op[{idx}] add_node requires node_id and class_type")
            if node_id in wf:
                raise WorkflowEditError(f"op[{idx}] node {node_id!r} already exists")
            inputs = op_item.get("inputs")
            if inputs is not None and not isinstance(inputs, dict):
                raise WorkflowEditError(f"op[{idx}] add_node inputs must be an object")
            node: dict[str, Any] = {"class_type": class_type, "inputs": copy.deepcopy(inputs or {})}
            title = op_item.get("title")
            if isinstance(title, str) and title.strip():
                node["_meta"] = {"title": title.strip()}
            wf[node_id] = node
        elif op == "remove_node":
            node_id = str(op_item.get("node_id") or op_item.get("nodeId") or "").strip()
            if node_id not in wf:
                raise WorkflowEditError(f"op[{idx}] node {node_id!r} does not exist")
            del wf[node_id]
        elif op == "set_input":
            node_id = str(op_item.get("node_id") or op_item.get("nodeId") or "").strip()
            inp_name = str(op_item.get("input") or "").strip()
            if node_id not in wf or not inp_name:
                raise WorkflowEditError(f"op[{idx}] set_input requires existing node_id and input")
            wf[node_id].setdefault("inputs", {})[inp_name] = copy.deepcopy(op_item.get("value"))
        elif op == "delete_input":
            node_id = str(op_item.get("node_id") or op_item.get("nodeId") or "").strip()
            inp_name = str(op_item.get("input") or "").strip()
            if node_id not in wf or not inp_name:
                raise WorkflowEditError(f"op[{idx}] delete_input requires existing node_id and input")
            wf[node_id].get("inputs", {}).pop(inp_name, None)
        elif op == "rewire":
            node_id = str(op_item.get("node_id") or op_item.get("nodeId") or "").strip()
            inp_name = str(op_item.get("input") or "").strip()
            from_node = str(op_item.get("from_node") or op_item.get("fromNode") or "").strip()
            from_slot = op_item.get("from_slot", op_item.get("fromSlot", 0))
            if (
                node_id not in wf
                or not inp_name
                or not from_node
                or not isinstance(from_slot, int)
                or from_slot < 0
            ):
                raise WorkflowEditError(
                    f"op[{idx}] rewire requires existing node_id, input, from_node and "
                    "non-negative int from_slot"
                )
            wf[node_id].setdefault("inputs", {})[inp_name] = [from_node, from_slot]
        elif op == "set_parameter":
            name = str(op_item.get("name") or "").strip()
            spec = op_item.get("spec")
            if not name or not isinstance(spec, dict):
                raise WorkflowEditError(f"op[{idx}] set_parameter requires name and spec object")
            mp.setdefault("parameters", {})[name] = copy.deepcopy(spec)
        elif op == "remove_parameter":
            name = str(op_item.get("name") or "").strip()
            if not name:
                raise WorkflowEditError(f"op[{idx}] remove_parameter requires name")
            mp.get("parameters", {}).pop(name, None)
        elif op == "set_model":
            model = op_item.get("model")
            if not isinstance(model, dict) or not model.get("node") or not model.get("input"):
                raise WorkflowEditError(f"op[{idx}] set_model requires model with node and input")
            models = list(mp.get("models") or [])
            models = [
                m
                for m in models
                if not (
                    isinstance(m, dict)
                    and m.get("node") == model["node"]
                    and m.get("input") == model["input"]
                )
            ]
            models.append(copy.deepcopy(model))
            mp["models"] = models
        elif op == "remove_model":
            node_id = str(op_item.get("node") or "").strip()
            inp_name = str(op_item.get("input") or "").strip()
            if not node_id or not inp_name:
                raise WorkflowEditError(f"op[{idx}] remove_model requires node and input")
            mp["models"] = [
                m
                for m in (mp.get("models") or [])
                if not (isinstance(m, dict) and m.get("node") == node_id and m.get("input") == inp_name)
            ]
        else:
            raise WorkflowEditError(f"op[{idx}] unknown operation {op!r}")
    return wf, mp


def _to_node_safety(ns: NodeSafety) -> WorkflowNodeSafety:
    return WorkflowNodeSafety(
        class_type=ns.class_type,
        tier=cast(Any, ns.tier.value),
        python_module=ns.python_module,
        package=ns.package,
        reason=ns.reason,
    )


def read_pack_view(plugin: ComfyUIPlugin, project_folder: Path | None = None) -> WorkflowPackRead:
    pack = plugin.pack
    revisions: list[WorkflowRevisionSummary] = []
    if project_folder is not None:
        try:
            store = ProjectWorkflowStore(project_folder)
            slug = slug_for_pack_id(plugin.id)
            if (store.workflows_dir / slug / META_FILE_NAME).is_file():
                meta = store.load_meta(slug)
                revisions = [
                    WorkflowRevisionSummary(
                        id=r.id,
                        parent=r.parent,
                        created_at=r.created_at,
                        workflow_hash=r.workflow_hash,
                        mapping_hash=r.mapping_hash,
                        note=r.note,
                    )
                    for r in meta.revisions
                ]
        except WorkflowStoreError:
            pass
    elif plugin._remote_revisions:
        revisions = [
            WorkflowRevisionSummary(
                id=rev_id,
                parent=parent,
                created_at=created_at,
                workflow_hash=rev_pack.workflow_hash,
                mapping_hash=rev_pack.mapping_hash,
                note=note,
            )
            for rev_id, parent, created_at, rev_pack, note in plugin._remote_revisions
        ]
    return WorkflowPackRead(
        plugin_id=plugin.id,
        role=plugin.role.value,
        origin=cast(Any, pack.origin),
        workflow=cast(Any, copy.deepcopy(pack.workflow)),
        mapping=cast(Any, pack.mapping.model_dump(mode="json", exclude_none=True)),
        workflow_hash=pack.workflow_hash,
        mapping_hash=pack.mapping_hash,
        revision=pack.revision,
        revisions=revisions,
    )


def search_plugin_nodes(
    plugin: ComfyUIPlugin,
    *,
    query: str = "",
    category: str = "",
    input_type: str = "",
    output_type: str = "",
    tiers: Sequence[str] | None = None,
    offset: int = 0,
    limit: int = 20,
    include_choices_for: Sequence[str] = (),
) -> WorkflowNodeSearchResult:
    object_info, err = fetch_object_info(plugin._client())
    if object_info is None:
        raise WorkflowEditError(err or "workflow server is unreachable")
    parsed_tiers: list[NodeTier] | None = None
    if tiers is not None:
        try:
            parsed_tiers = [NodeTier(t) for t in tiers]
        except ValueError as exc:
            raise WorkflowEditError(f"invalid node safety tier: {exc}") from None
    page = search_nodes(
        object_info,
        query=query,
        category=category,
        input_type=input_type,
        output_type=output_type,
        tiers=parsed_tiers,
        offset=offset,
        limit=limit,
        include_choices_for=include_choices_for,
    )
    return WorkflowNodeSearchResult(
        total=page.total,
        offset=page.offset,
        limit=page.limit,
        next_offset=page.next_offset,
        items=cast(Any, list(page.items)),
    )


def validate_plugin_edit(
    plugin: ComfyUIPlugin,
    *,
    workflow: dict[str, Any] | None = None,
    mapping: dict[str, Any] | None = None,
    ops: Sequence[dict[str, Any]] | None = None,
    new_pack: bool = False,
) -> WorkflowValidationResult:
    if new_pack:
        if workflow is None or mapping is None:
            raise WorkflowEditError("validating a new workflow pack requires both workflow and mapping")
        cand_wf = copy.deepcopy(workflow)
        cand_map = copy.deepcopy(mapping)
    else:
        cand_wf = copy.deepcopy(plugin.pack.workflow if workflow is None else workflow)
        cand_map = copy.deepcopy(
            plugin.pack.mapping.model_dump(mode="json", exclude_none=True) if mapping is None else mapping
        )
    if ops:
        cand_wf, cand_map = apply_workflow_ops(cand_wf, cand_map, ops)

    base = None if new_pack else plugin.pack
    report = validate_candidate_live(cand_wf, cand_map, client=plugin._client(), base=base, new_pack=new_pack)

    if report.pack is not None:
        canonical_map = report.pack.mapping.model_dump(mode="json", exclude_none=True)
        wf_hash = _sha256_bytes(_serialize_json(cand_wf))
        map_hash = _sha256_bytes(_serialize_json(canonical_map))
        diff = diff_packs(base, report.pack)
        diff_view = WorkflowDiffView(
            summary=diff.summary(),
            lines=diff.lines(),
            changes=[
                WorkflowDiffChange(
                    section=c.section,
                    action=c.action,
                    subject=c.subject,
                    text=c.text,
                    before=cast(Any, c.before),
                    after=cast(Any, c.after),
                )
                for c in diff.changes
            ],
            changes_models=diff.changes_models,
        )
        licence_flagged = any(
            i.code in (IssueCode.STALE_MODEL_LICENCE, IssueCode.UNVERIFIED_LICENCE) for i in report.issues
        )
        ml = report.pack.mapping.model_license
        licence_unknown = ml is None or not ml.name.strip()
        if new_pack:
            adds_unknown = bool(report.pack.mapping.models) and (licence_unknown or licence_flagged)
        else:
            adds_unknown = diff.changes_models and (licence_unknown or licence_flagged)
        if adds_unknown or ml is None or not ml.name.strip():
            resolved_licence = ModelLicence(status="unknown")
        else:
            try:
                resolved_licence = ModelLicence(status="declared", **ml.model_dump(exclude_unset=True))
            except ValueError:
                resolved_licence = ModelLicence(status="unknown")
    else:
        canonical_map = cand_map
        wf_hash = _sha256_bytes(_serialize_json(cand_wf))
        map_hash = _sha256_bytes(_serialize_json(cand_map))
        diff_view = WorkflowDiffView()
        adds_unknown = False
        resolved_licence = ModelLicence(status="unknown")

    return WorkflowValidationResult(
        ok=report.ok,
        live_checked=report.live_checked,
        live_skipped_reason=report.live_skipped_reason,
        uses_only_builtin_nodes=report.uses_only_builtin_nodes,
        adds_unknown_licence_model=adds_unknown,
        model_licence=resolved_licence,
        nodes=[_to_node_safety(ns) for ns in report.node_safety],
        issues=[
            WorkflowValidationIssue(
                severity=i.severity,
                code=i.code.value,
                message=i.message,
                node_id=i.node_id,
                class_type=i.class_type,
                input=i.input,
                value=cast(Any, i.value),
                available_count=i.available_count,
                suggestions=list(i.suggestions),
            )
            for i in report.issues
        ],
        diff=diff_view,
        workflow=cast(Any, cand_wf),
        mapping=cast(Any, canonical_map),
        workflow_hash=wf_hash,
        mapping_hash=map_hash,
        before_workflow_hash=None if new_pack else plugin.pack.workflow_hash,
        before_mapping_hash=None if new_pack else plugin.pack.mapping_hash,
    )


def _build_in_memory_pack(
    workflow: dict[str, Any], mapping: dict[str, Any], *, revision: str
) -> WorkflowPack:
    wf_bytes = _serialize_json(workflow)
    spec = MappingSpec.model_validate(mapping)
    map_bytes = _serialize_json(spec.model_dump(mode="json", exclude_none=True))
    parsed_wf = _parse_workflow_graph(wf_bytes, spec.id)
    pack = WorkflowPack(
        mapping=spec,
        workflow=parsed_wf,
        workflow_hash=_sha256_bytes(wf_bytes),
        mapping_hash=_sha256_bytes(map_bytes),
        origin="project",
        revision=revision,
    )
    pack.validate_references()
    return pack


def apply_plugin_edit(
    plugin: ComfyUIPlugin,
    project_folder: Path | None,
    workflow: dict[str, Any],
    mapping: dict[str, Any],
    *,
    diff: dict[str, Any] | None = None,
    note: str = "",
    expected: WorkflowBase | None = None,
    operation_key: str | None = None,
) -> WorkflowWriteResult:
    """Write an edit as a new revision; with `expected`, only over that base (compared under the lock)."""
    with _WRITE_LOCK:
        if project_folder is None:
            _check_base(expected, (plugin.pack.workflow_hash, plugin.pack.mapping_hash), "apply")
        else:
            store = ProjectWorkflowStore(project_folder)
            _check_base(
                expected, _live_local(plugin, store, slug_for_pack_id(plugin.id), fallback=True), "apply"
            )
        return _apply_unlocked(plugin, project_folder, workflow, mapping, diff=diff, note=note)


def _apply_unlocked(
    plugin: ComfyUIPlugin,
    project_folder: Path | None,
    workflow: dict[str, Any],
    mapping: dict[str, Any],
    *,
    diff: dict[str, Any] | None = None,
    note: str = "",
) -> WorkflowWriteResult:
    before_wf = plugin.pack.workflow_hash
    before_map = plugin.pack.mapping_hash
    if project_folder is None:
        # Remote server mode: store immutable revision in memory and update plugin pack in place.
        if plugin._remote_base_pack is None:
            plugin._remote_base_pack = plugin.pack
        parent = plugin.pack.revision
        rev_id = f"r{len(plugin._remote_revisions) + 1:04d}"
        try:
            new_pack = _build_in_memory_pack(workflow, mapping, revision=rev_id)
        except Exception as exc:
            raise WorkflowEditError(str(exc)) from None
        plugin._remote_revisions.append((rev_id, parent, datetime.now(UTC).isoformat(), new_pack, note))
        plugin._set_pack(new_pack)
        return WorkflowWriteResult(
            plugin_id=plugin.id,
            revision=rev_id,
            deactivated=False,
            before_workflow_hash=before_wf,
            after_workflow_hash=new_pack.workflow_hash,
            before_mapping_hash=before_map,
            after_mapping_hash=new_pack.mapping_hash,
        )

    store = ProjectWorkflowStore(project_folder)
    slug = slug_for_pack_id(plugin.id)
    meta_path = store.workflows_dir / slug / META_FILE_NAME
    try:
        if meta_path.is_file() and store.load_meta(slug).active:
            saved = store.save_revision(slug, workflow, mapping, diff=diff, note=note)
        else:
            saved = store.copy_from_pack(
                plugin.pack, workflow=workflow, mapping=mapping, diff=diff, note=note
            )
    except WorkflowStoreError as exc:
        raise WorkflowEditError(str(exc)) from None
    return WorkflowWriteResult(
        plugin_id=saved.mapping.id,
        revision=saved.revision,
        deactivated=False,
        before_workflow_hash=before_wf,
        after_workflow_hash=saved.workflow_hash,
        before_mapping_hash=before_map,
        after_mapping_hash=saved.mapping_hash,
        workflow_snapshot=saved.workflow_snapshot,
        mapping_snapshot=saved.mapping_snapshot,
    )


def create_plugin_pack(
    plugin: ComfyUIPlugin,
    project_folder: Path | None,
    pack_id: str,
    role: str,
    workflow: dict[str, Any],
    mapping: dict[str, Any],
    *,
    base_plugin_id: str | None = None,
    diff: dict[str, Any] | None = None,
    note: str = "",
    expected: WorkflowBase | None = None,
    operation_key: str | None = None,
) -> WorkflowWriteResult:
    """Create a project-local pack; with `expected` (absent), only while no active pack has the id."""
    if project_folder is None:
        raise WorkflowEditError("creating a new workflow pack requires an open project folder")
    store = ProjectWorkflowStore(project_folder)
    with _WRITE_LOCK:
        _check_base(expected, _live_local(plugin, store, slug_for_pack_id(pack_id), fallback=False), "create")
        return _create_unlocked(
            store, pack_id, role, workflow, mapping, base_plugin_id=base_plugin_id, diff=diff, note=note
        )


def _create_unlocked(
    store: ProjectWorkflowStore,
    pack_id: str,
    role: str,
    workflow: dict[str, Any],
    mapping: dict[str, Any],
    *,
    base_plugin_id: str | None,
    diff: dict[str, Any] | None,
    note: str,
) -> WorkflowWriteResult:
    updated_mapping = copy.deepcopy(mapping)
    updated_mapping["id"] = pack_id
    updated_mapping["role"] = role
    origin = "bundled" if base_plugin_id else "scratch"
    try:
        saved = store.create_pack(
            workflow,
            updated_mapping,
            origin=cast(Any, origin),
            origin_pack_id=base_plugin_id,
            diff=diff,
            note=note,
        )
    except WorkflowStoreError as exc:
        raise WorkflowEditError(str(exc)) from None
    return WorkflowWriteResult(
        plugin_id=saved.mapping.id,
        revision=saved.revision,
        deactivated=False,
        before_workflow_hash=None,
        after_workflow_hash=saved.workflow_hash,
        before_mapping_hash=None,
        after_mapping_hash=saved.mapping_hash,
        workflow_snapshot=saved.workflow_snapshot,
        mapping_snapshot=saved.mapping_snapshot,
    )


def revert_plugin_pack(
    plugin: ComfyUIPlugin,
    project_folder: Path | None,
    revision_id: str | None = None,
    *,
    expected: WorkflowBase | None = None,
    operation_key: str | None = None,
) -> WorkflowWriteResult:
    """Revert to a revision or to the base pack; with `expected`, only from that live pack."""
    with _WRITE_LOCK:
        if project_folder is None:
            _check_base(expected, (plugin.pack.workflow_hash, plugin.pack.mapping_hash), "revert")
        else:
            store = ProjectWorkflowStore(project_folder)
            _check_base(
                expected, _live_local(plugin, store, slug_for_pack_id(plugin.id), fallback=True), "revert"
            )
        return _revert_unlocked(plugin, project_folder, revision_id)


def _revert_unlocked(
    plugin: ComfyUIPlugin,
    project_folder: Path | None,
    revision_id: str | None,
) -> WorkflowWriteResult:
    before_wf = plugin.pack.workflow_hash
    before_map = plugin.pack.mapping_hash
    if project_folder is None:
        if revision_id is None:
            if plugin._remote_base_pack is None:
                raise WorkflowEditError(f"workflow pack {plugin.id!r} has no edits to revert")
            base = plugin._remote_base_pack
            plugin._set_pack(base)
            return WorkflowWriteResult(
                plugin_id=plugin.id,
                revision=base.revision,
                deactivated=True,
                before_workflow_hash=before_wf,
                after_workflow_hash=base.workflow_hash,
                before_mapping_hash=before_map,
                after_mapping_hash=base.mapping_hash,
            )
        for rev_id, _, _, rev_pack, _ in plugin._remote_revisions:
            if rev_id == revision_id:
                plugin._set_pack(rev_pack)
                return WorkflowWriteResult(
                    plugin_id=plugin.id,
                    revision=rev_id,
                    deactivated=False,
                    before_workflow_hash=before_wf,
                    after_workflow_hash=rev_pack.workflow_hash,
                    before_mapping_hash=before_map,
                    after_mapping_hash=rev_pack.mapping_hash,
                )
        raise WorkflowEditError(f"unknown revision {revision_id!r} for {plugin.id!r}")

    store = ProjectWorkflowStore(project_folder)
    slug = slug_for_pack_id(plugin.id)
    try:
        if revision_id is not None:
            reverted = store.revert_to_revision(slug, revision_id)
            return WorkflowWriteResult(
                plugin_id=reverted.mapping.id,
                revision=reverted.revision,
                deactivated=False,
                before_workflow_hash=before_wf,
                after_workflow_hash=reverted.workflow_hash,
                before_mapping_hash=before_map,
                after_mapping_hash=reverted.mapping_hash,
                workflow_snapshot=reverted.workflow_snapshot,
                mapping_snapshot=reverted.mapping_snapshot,
            )
        store.deactivate_pack(slug)
        return WorkflowWriteResult(
            plugin_id=plugin.id,
            revision=None,
            deactivated=True,
            before_workflow_hash=before_wf,
            after_workflow_hash=None,
            before_mapping_hash=before_map,
            after_mapping_hash=None,
        )
    except WorkflowStoreError as exc:
        raise WorkflowEditError(str(exc)) from None


def check_plugin_safety(plugin: ComfyUIPlugin) -> WorkflowSafetyReport:
    """Run the node safety check on the active pack (used before running project-local packs)."""
    pack = plugin.pack
    class_types = sorted(
        {
            str(node["class_type"])
            for node in pack.workflow.values()
            if isinstance(node, dict) and "class_type" in node
        }
    )
    live_checked = False
    live_skipped_reason: str | None = None
    blocked: list[WorkflowNodeSafety] = []
    custom: list[WorkflowNodeSafety] = []
    object_info, err = fetch_object_info(plugin._client())
    if object_info is not None:
        live_checked = True
        classified = classify_nodes(class_types, object_info)
        for ns in classified.values():
            if ns.tier is NodeTier.BLOCKED:
                blocked.append(_to_node_safety(ns))
            elif ns.tier is NodeTier.CUSTOM:
                custom.append(_to_node_safety(ns))
    else:
        live_skipped_reason = err or "workflow server is unreachable"
        # Even offline, run the static name/category denylist so blocked nodes are never allowed.
        for ct in class_types:
            denial = _denial(ct, {}, None)
            if denial is not None:
                blocked.append(
                    WorkflowNodeSafety(
                        class_type=ct,
                        tier="blocked",
                        reason=denial,
                    )
                )

    models: list[dict[str, Any]] = []
    for m in pack.mapping.models:
        if m.parameter is not None and m.parameter in pack.mapping.parameters:
            default_file = pack.mapping.parameters[m.parameter].default
        else:
            default_file = pack.workflow.get(m.node, {}).get("inputs", {}).get(m.input)
        models.append(
            {
                "name": m.name,
                "node": m.node,
                "input": m.input,
                "file": default_file,
                "optional": m.optional,
            }
        )

    parts = [f"{len(pack.workflow)} nodes ({len(class_types)} classes)"]
    if blocked:
        parts.append(f"BLOCKED nodes: {', '.join(fmt_name(n.class_type) for n in blocked)}")
    if custom:
        pkgs = sorted({n.package or n.class_type for n in custom})
        parts.append(f"custom nodes: {', '.join(fmt_name(p) for p in pkgs)}")
    if models:
        parts.append(f"models: {', '.join(fmt(m['file']) for m in models if m['file'])}")
    if not live_checked:
        parts.append("live server check skipped (server unreachable)")

    return WorkflowSafetyReport(
        ok=not blocked,
        live_checked=live_checked,
        live_skipped_reason=live_skipped_reason,
        workflow_hash=pack.workflow_hash,
        mapping_hash=pack.mapping_hash,
        blocked_nodes=blocked,
        custom_nodes=custom,
        node_count=len(pack.workflow),
        models=cast(Any, models),
        model_licence=plugin.model_licence,
        summary="; ".join(parts),
        contents=diff_packs(None, pack).lines(),
    )
