"""Node safety tiers for assistant graph edits.

Every ``class_type`` in an edited graph is put in one tier, using the node's ``/object_info`` entry:

- ``builtin``: a ComfyUI built-in node (``python_module`` is ``nodes``, ``comfy.*`` or
  ``comfy_extras.*``). Allowed.
- ``custom``: a custom node already installed on the user's ComfyUI server. Allowed with a warning
  naming its package.
- ``blocked``: a node that reads or writes arbitrary paths, reaches the network or runs code
  (judged from its class name, display name, category, free-text inputs and module). Blocked.
- ``missing``: not installed on the server. Rejected. Nothing here ever installs a node or
  downloads a model.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .graph import ObjectInfo, node_inputs


class NodeTier(StrEnum):
    BUILTIN = "builtin"
    CUSTOM = "custom"
    BLOCKED = "blocked"
    MISSING = "missing"


BUILTIN_MODULES = ("nodes",)
BUILTIN_MODULE_PREFIXES = ("comfy.", "comfy_extras.")
NETWORK_MODULE_PREFIXES = ("comfy_api_nodes",)
"""ComfyUI's own API nodes send the job to a paid external service."""

EXEC_WORDS = frozenset(
    {"exec", "execute", "eval", "python", "py", "script", "shell", "cmd", "command", "subprocess"}
    | {"terminal", "bash", "powershell"}
)
NETWORK_WORDS = frozenset(
    {"http", "https", "url", "uri", "webhook", "request", "requests", "download", "downloader"}
    | {"upload", "uploader", "websocket", "socket", "ftp", "sftp", "s3", "smtp", "email"}
    | {"discord", "telegram", "slack", "api"}
)
PATH_WORDS = frozenset({"path", "filepath", "folder", "directory", "dir", "disk", "filesystem"})
FILE_ACTION_WORDS = frozenset({"read", "write", "delete", "save", "load", "open", "copy", "move"})
DENIED_TEXT_INPUTS = frozenset(
    {"path", "file_path", "filepath", "folder", "folder_path", "directory", "dir", "output_path"}
    | {"input_path", "save_path", "url", "uri", "endpoint", "webhook", "webhook_url", "host"}
    | {"command", "cmd", "code", "script", "python_code"}
)
"""Free-text (``STRING``) inputs with these names take a path, an address or code."""

_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def _words(text: str) -> set[str]:
    return {word.lower() for word in _WORD.findall(text)}


@dataclass(frozen=True)
class NodeSafety:
    """The safety tier of one node class and why."""

    class_type: str
    tier: NodeTier
    python_module: str | None
    package: str | None
    reason: str

    @property
    def allowed(self) -> bool:
        return self.tier in (NodeTier.BUILTIN, NodeTier.CUSTOM)

    def to_dict(self) -> dict[str, Any]:
        return {
            "classType": self.class_type,
            "tier": self.tier.value,
            "pythonModule": self.python_module,
            "package": self.package,
            "reason": self.reason,
        }


def _package(python_module: str) -> str:
    if python_module.startswith("custom_nodes."):
        parts = python_module.split(".")
        return parts[1] if len(parts) > 1 and parts[1] else python_module
    return python_module


def _is_builtin(python_module: str) -> bool:
    return python_module in BUILTIN_MODULES or python_module.startswith(BUILTIN_MODULE_PREFIXES)


def _denial(class_type: str, info: dict[str, Any], python_module: str | None) -> str | None:
    if python_module is not None and python_module.startswith(NETWORK_MODULE_PREFIXES):
        return f"sends data to an external service (module {python_module})"
    words = _words(class_type)
    for key in ("display_name", "category"):
        value = info.get(key)
        if isinstance(value, str):
            words |= _words(value)
    if hit := sorted(words & EXEC_WORDS):
        return f"may run code ({hit[0]!r} in its name or category)"
    if hit := sorted(words & NETWORK_WORDS):
        return f"may reach the network ({hit[0]!r} in its name or category)"
    if hit := sorted(words & PATH_WORDS):
        return f"may read or write files outside ComfyUI's folders ({hit[0]!r} in its name or category)"
    if "file" in words and (hit := sorted(words & FILE_ACTION_WORDS)):
        return f"may read or write arbitrary files ({hit[0]!r} and 'file' in its name)"
    for spec in node_inputs(info):
        if spec.type == "STRING" and spec.name.lower() in DENIED_TEXT_INPUTS:
            return f"takes a free-text {spec.name!r} input (a path, address or code)"
    return None


def classify_node(class_type: str, object_info: ObjectInfo) -> NodeSafety:
    """Classify one node class against the server's ``/object_info``."""
    info = object_info.get(class_type)
    if not isinstance(info, dict):
        return NodeSafety(
            class_type=class_type,
            tier=NodeTier.MISSING,
            python_module=None,
            package=None,
            reason="not installed on this ComfyUI server",
        )
    raw_module = info.get("python_module")
    python_module = raw_module if isinstance(raw_module, str) and raw_module else None
    builtin = python_module is not None and _is_builtin(python_module)
    package = None if builtin or python_module is None else _package(python_module)
    denial = _denial(class_type, info, python_module)
    if denial is not None:
        return NodeSafety(class_type, NodeTier.BLOCKED, python_module, package, denial)
    if builtin:
        return NodeSafety(class_type, NodeTier.BUILTIN, python_module, None, "built-in ComfyUI node")
    if package is None:
        return NodeSafety(
            class_type, NodeTier.CUSTOM, None, None, "installed, but the server does not say where it is from"
        )
    return NodeSafety(class_type, NodeTier.CUSTOM, python_module, package, f"custom node from {package}")


def classify_nodes(class_types: Iterable[str], object_info: ObjectInfo) -> dict[str, NodeSafety]:
    """Classify several node classes; the result is ordered by class name."""
    return {ct: classify_node(ct, object_info) for ct in sorted(set(class_types))}
