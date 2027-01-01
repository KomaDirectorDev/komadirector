"""Ephemeral in-memory staging buffer for validated workflow edits.

Two-step stage -> apply:
1. `validate_workflow_edit` validates a candidate workflow + mapping and stages it here, returning
   a short-lived `proposal_id`, `workflow_hash`, `mapping_hash` and core-computed diff.
2. `apply_workflow_edit` / `create_workflow_pack` binds the user's grant to `(proposal_id,
   workflow_hash, mapping_hash)` (well under `MAX_ARGS_CHARS = 32_000`) and writes the exact
   staged candidate, so neither the agent nor a race can substitute different graph bytes after
   approval.

A proposal is bound to the project opening and the plugin instance that validated it, and carries
the base it was validated against; the write compares that base with the live one where the pack is
stored (docs/design/project-opening-queue.md, "Registry and workflow edits").
"""

from __future__ import annotations

import copy
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .logs import outside
from .plugins.contract import ModelLicence
from .plugins.workflow import (
    WorkflowBase,
    WorkflowDiffView,
    WorkflowEditError,
    WorkflowNodeSafety,
    WorkflowValidationResult,
)

log = logging.getLogger(__name__)

PROPOSAL_TTL_SEC = 30 * 60.0
MAX_PROPOSALS = 64


@dataclass(frozen=True)
class StagedProposal:
    """A validated workflow edit waiting to be applied.

    It is bound to the project opening and the plugin instance that validated it, so it is written
    only in that opening, only by that instance, and only over the base it was validated against
    (`base`).
    """

    proposal_id: str
    project_folder: Path | None
    plugin_id: str
    target_pack_id: str
    new_pack: bool
    workflow: dict[str, Any]
    mapping: dict[str, Any]
    workflow_hash: str
    mapping_hash: str
    before_workflow_hash: str | None
    before_mapping_hash: str | None
    diff: WorkflowDiffView
    uses_only_builtin_nodes: bool
    adds_unknown_licence_model: bool
    live_checked: bool
    nodes: tuple[WorkflowNodeSafety, ...]
    created_at: float
    live_skipped_reason: str | None = None
    model_licence: ModelLicence = field(default_factory=lambda: ModelLicence(status="unknown"))
    opening: str | None = None
    """The project opening it was validated in (`none`: no project); only that opening may write it."""
    provider: object | None = field(default=None, compare=False, repr=False)
    """The plugin instance that validated it: the only one that may write it."""

    @property
    def auto_safe(self) -> bool:
        """True only when every node is built-in (live-checked) and no unknown-licence model is added."""
        return self.uses_only_builtin_nodes and not self.adds_unknown_licence_model

    @property
    def base(self) -> WorkflowBase:
        """The pack the write must find in place: the validated before hashes, or none for a new pack."""
        if self.new_pack:
            return WorkflowBase(absent=True)
        return WorkflowBase(workflow_hash=self.before_workflow_hash, mapping_hash=self.before_mapping_hash)


class WorkflowProposalStore:
    """Thread-safe, TTL- and size-bounded ephemeral staging buffer for workflow edit proposals."""

    def __init__(self, *, ttl_sec: float = PROPOSAL_TTL_SEC, max_items: int = MAX_PROPOSALS) -> None:
        self._ttl_sec = ttl_sec
        self._max_items = max_items
        self._items: dict[str, StagedProposal] = {}
        self._lock = threading.Lock()

    def _prune_unlocked(self, now: float) -> None:
        cutoff = now - self._ttl_sec
        expired = [pid for pid, item in self._items.items() if item.created_at < cutoff]
        for pid in expired:
            del self._items[pid]
        while len(self._items) >= self._max_items:
            oldest = min(self._items.values(), key=lambda i: i.created_at)
            self._items.pop(oldest.proposal_id, None)

    def stage(
        self,
        *,
        project_folder: Path | None,
        plugin_id: str,
        target_pack_id: str,
        new_pack: bool,
        validation: WorkflowValidationResult,
        opening: str | None = None,
        provider: object | None = None,
    ) -> StagedProposal:
        """Stage a validated edit and return it with its new `proposal_id`.

        `opening` and `provider` bind it to the opening and plugin instance that validated it:
        `peek` refuses it in another opening or for another instance.
        """
        now = time.monotonic()
        proposal_id = f"wp-{secrets.token_hex(8)}"
        proposal = StagedProposal(
            proposal_id=proposal_id,
            project_folder=project_folder.resolve() if project_folder is not None else None,
            plugin_id=plugin_id,
            target_pack_id=target_pack_id,
            new_pack=new_pack,
            workflow=copy.deepcopy(dict(validation.workflow)),
            mapping=copy.deepcopy(dict(validation.mapping)),
            workflow_hash=validation.workflow_hash,
            mapping_hash=validation.mapping_hash,
            before_workflow_hash=validation.before_workflow_hash,
            before_mapping_hash=validation.before_mapping_hash,
            diff=validation.diff,
            uses_only_builtin_nodes=validation.uses_only_builtin_nodes,
            adds_unknown_licence_model=validation.adds_unknown_licence_model,
            live_checked=validation.live_checked,
            live_skipped_reason=validation.live_skipped_reason,
            model_licence=validation.model_licence,
            nodes=tuple(validation.nodes),
            created_at=now,
            opening=opening,
            provider=provider,
        )
        with self._lock:
            self._prune_unlocked(now)
            self._items[proposal_id] = proposal
        return proposal

    def get(self, proposal_id: str) -> StagedProposal | None:
        """The staged proposal, or None when it is gone or expired."""
        now = time.monotonic()
        with self._lock:
            item = self._items.get(proposal_id)
            if item is None:
                return None
            if now - item.created_at > self._ttl_sec:
                self._items.pop(proposal_id, None)
                return None
            return item

    def consume(
        self,
        proposal_id: str,
        *,
        workflow_hash: str,
        mapping_hash: str,
        project_folder: Path | None,
        expected_plugin_id: str | None = None,
        expected_pack_id: str | None = None,
        new_pack: bool | None = None,
    ) -> StagedProposal:
        """`peek` the proposal and remove it at once (a caller that never needs it again)."""
        item = self.peek(
            proposal_id,
            workflow_hash=workflow_hash,
            mapping_hash=mapping_hash,
            project_folder=project_folder,
            expected_plugin_id=expected_plugin_id,
            expected_pack_id=expected_pack_id,
            new_pack=new_pack,
        )
        self.discard(proposal_id)
        return item

    def peek(
        self,
        proposal_id: str,
        *,
        workflow_hash: str,
        mapping_hash: str,
        project_folder: Path | None,
        expected_plugin_id: str | None = None,
        expected_pack_id: str | None = None,
        new_pack: bool | None = None,
        opening: str | None = None,
        provider: object | None = None,
    ) -> StagedProposal:
        """The staged proposal, checked against what the caller was approved for; it stays staged.

        A write reads the proposal with this and `discard`s it once the write committed or its outcome
        is unknown: a write refused before it touched anything leaves the proposal usable again.
        `opening` and `provider` (when given) must be the ones it was staged with. Raises
        `WorkflowEditError` when the proposal is gone, expired or does not match.
        """
        now = time.monotonic()
        resolved_folder = project_folder.resolve() if project_folder is not None else None
        with self._lock:
            item = self._items.get(proposal_id)
            if item is None or now - item.created_at > self._ttl_sec:
                self._items.pop(proposal_id, None)
                raise WorkflowEditError(
                    f"staged workflow proposal {outside(proposal_id)} not found or expired"
                )
            if item.project_folder != resolved_folder:
                raise WorkflowEditError("staged workflow proposal belongs to a different project")
            if expected_plugin_id is not None and item.plugin_id != expected_plugin_id:
                raise WorkflowEditError(
                    f"proposal {proposal_id!r} was staged for {outside(item.plugin_id)}, "
                    f"not {outside(expected_plugin_id)}"
                )
            if expected_pack_id is not None and item.target_pack_id != expected_pack_id:
                raise WorkflowEditError(
                    f"proposal {proposal_id!r} targets pack {outside(item.target_pack_id)}, "
                    f"not {outside(expected_pack_id)}"
                )
            if new_pack is not None and item.new_pack != new_pack:
                raise WorkflowEditError(f"proposal {proposal_id!r} mode does not match this operation")
            if item.workflow_hash != workflow_hash or item.mapping_hash != mapping_hash:
                raise WorkflowEditError(
                    f"proposal {proposal_id!r} hashes do not match the approved workflow/mapping hashes"
                )
            if opening is not None and item.opening != opening:
                log.info("workflow proposal refused: it was staged in another project opening")
                raise WorkflowEditError("staged workflow proposal belongs to a different project opening")
            if provider is not None and item.provider is not provider:
                log.info("workflow proposal refused: another plugin instance would write it")
                raise WorkflowEditError(
                    f"plugin {outside(item.plugin_id)} changed since proposal {proposal_id!r} was validated; "
                    "validate the edit again"
                )
            return item

    def discard(self, proposal_id: str) -> None:
        """Remove a proposal that was written, or whose write may have been (it is never reused)."""
        with self._lock:
            self._items.pop(proposal_id, None)

    def clear(self) -> None:
        """Forget every proposal (a project switch or Save as)."""
        with self._lock:
            self._items.clear()
