"""Check doc-comment rules on new or changed public symbols only.

Usage:
    python .github/scripts/check-doc-comments.py [--base <git-ref> [--head <git-ref>]]
    python .github/scripts/check-doc-comments.py --files <path>... [--base <git-ref>]

In GitHub Actions ``pull_request`` runs (when neither ``--base`` nor ``--files`` is passed),
derives the changed-file list from a rename-aware NUL-delimited ``git diff`` between the
immutable ``pull_request.base.sha`` and ``pull_request.head.sha`` in ``GITHUB_EVENT_PATH``
(never querying the live PR files API) and fails if either commit or the diff cannot be read.
Only newly added or modified public symbols under ``core/src/``, ``plugins/*/src/``, and
``app/*/src/`` (excluding ``app/core-client/src/generated/``) are checked; untouched sibling
symbols and private docstrings are never flagged, and inline ``# noqa: D...`` /
``eslint-disable`` suppressions are rejected.
"""

from __future__ import annotations

import argparse
import ast
import copy
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("komadirector.check_doc_comments")

REPO_ROOT = Path(__file__).resolve().parents[2]
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

_PY_SRC_RE = re.compile(r"^(?:core|plugins/[^/]+)/src/.+\.py$")
_TS_SRC_RE = re.compile(r"^app/[^/]+/src/.+\.tsx?$")
_TS_GENERATED_PREFIX = "app/core-client/src/generated/"

_NOQA_RE = re.compile(r"#\s*(?:ruff:\s*)?noqa(?:\s*:\s*([^\n#]*))?", re.IGNORECASE)
_NOQA_D_CODE_RE = re.compile(r"\bD\d*\b")
_FILE_NOQA_RE = re.compile(r"^\s*#\s*(?:ruff:\s*noqa|flake8:\s*noqa)(?:\s*:\s*([^\n#]*))?", re.IGNORECASE)


@dataclass(frozen=True)
class ChangedFile:
    """One file entry parsed from ``git diff --name-status -M -z``."""

    status: str
    old_path: str | None
    new_path: str


@dataclass(frozen=True)
class PythonSymbol:
    """Extracted public Python symbol used for base-vs-head AST diffing."""

    key: str
    fingerprint: str
    header_start: int
    header_end: int
    full_end: int


@dataclass(frozen=True)
class DocViolation:
    """One reported doc-comment violation across Python or TypeScript."""

    file_path: str
    line: int
    code: str
    symbol: str
    message: str


def normalize_repo_path(raw: str, repo_root: Path = REPO_ROOT) -> str:
    """Normalize a file path to a forward-slash path relative to ``repo_root``.

    Args:
        raw: Input file path (relative or absolute).
        repo_root: Repository root directory.

    Returns:
        POSIX-formatted path relative to ``repo_root`` when inside it, else POSIX string.
    """
    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return candidate.as_posix()
    return raw.replace("\\", "/").removeprefix("./")


def parse_name_status_z(raw: bytes) -> list[ChangedFile]:
    """Parse NUL-delimited ``git diff --name-status -M -z`` output.

    Preserves non-ASCII paths and paths with spaces or quotes verbatim, tracks renames and copies,
    skips deleted files, and raises ``RuntimeError`` on truncated or malformed records.

    Args:
        raw: Raw stdout bytes from ``git diff --name-status -M -z``.

    Returns:
        List of non-deleted :class:`ChangedFile` entries with ``old_path`` and ``new_path``.

    Raises:
        RuntimeError: If the NUL-delimited stream is truncated or contains an unknown status code.
    """
    if not raw:
        return []
    tokens = raw.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()

    entries: list[ChangedFile] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx].decode("utf-8", errors="surrogateescape")
        idx += 1
        if not status:
            raise RuntimeError("Unexpected empty status token in git diff output")
        kind = status[0]
        if kind in {"R", "C"}:
            if idx + 1 >= len(tokens):
                raise RuntimeError(f"Truncated rename/copy record in git diff output for status {status!r}")
            old_path = tokens[idx].decode("utf-8")
            new_path = tokens[idx + 1].decode("utf-8")
            idx += 2
            entries.append(ChangedFile(status=kind, old_path=old_path, new_path=new_path))
        elif kind in {"A", "M", "T", "D", "U"}:
            if idx >= len(tokens):
                raise RuntimeError(f"Truncated path record in git diff output for status {status!r}")
            path = tokens[idx].decode("utf-8")
            idx += 1
            if kind == "D":
                continue
            entries.append(
                ChangedFile(
                    status=kind,
                    old_path=None if kind == "A" else path,
                    new_path=path,
                )
            )
        else:
            raise RuntimeError(f"Unsupported git diff status token: {status!r}")
    return entries


def filter_changed_targets(
    entries: list[ChangedFile],
    repo_root: Path = REPO_ROOT,
    require_on_disk: bool = True,
) -> tuple[list[ChangedFile], list[ChangedFile]]:
    """Partition changed files into Python and TypeScript doc-lint target entries.

    Args:
        entries: Changed file records from git diff or CLI flags.
        repo_root: Repository root directory.
        require_on_disk: When ``True``, skip files that do not exist on disk.

    Returns:
        Tuple ``(python_entries, ts_entries)`` sorted by ``new_path``.
    """
    py_map: dict[str, ChangedFile] = {}
    ts_map: dict[str, ChangedFile] = {}
    for entry in entries:
        rel_new = normalize_repo_path(entry.new_path, repo_root)
        rel_old = normalize_repo_path(entry.old_path, repo_root) if entry.old_path is not None else None
        if require_on_disk and not (repo_root / rel_new).is_file():
            continue
        normalized = ChangedFile(status=entry.status, old_path=rel_old, new_path=rel_new)
        if _PY_SRC_RE.match(rel_new):
            py_map[rel_new] = normalized
        elif _TS_SRC_RE.match(rel_new) and not rel_new.startswith(_TS_GENERATED_PREFIX):
            ts_map[rel_new] = normalized
    return [py_map[k] for k in sorted(py_map)], [ts_map[k] for k in sorted(ts_map)]


def filter_doc_lint_targets(
    paths: list[str],
    repo_root: Path = REPO_ROOT,
) -> tuple[list[str], list[str]]:
    """Partition plain file paths into existing Python and TypeScript doc-lint target paths.

    Args:
        paths: Repository-relative (or absolute) file paths.
        repo_root: Repository root directory used to verify files exist.

    Returns:
        Tuple ``(python_files, ts_files)`` of sorted POSIX paths (``ts_files`` relative to ``app/``).
    """
    entries = [ChangedFile(status="M", old_path=p, new_path=p) for p in paths]
    py_entries, ts_entries = filter_changed_targets(entries, repo_root=repo_root, require_on_disk=True)
    return (
        [e.new_path for e in py_entries],
        [e.new_path.removeprefix("app/") for e in ts_entries],
    )


def _run_git(args: list[str], repo_root: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo_root,
        capture_output=True,
    )


def _git_ref_exists(ref: str, repo_root: Path) -> bool:
    if ref == EMPTY_TREE_SHA:
        return True
    proc = _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], repo_root)
    return proc.returncode == 0


def _git_has_parents(ref: str, repo_root: Path) -> bool:
    proc = _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^1"], repo_root)
    return proc.returncode == 0


def resolve_pr_event_shas(event_path: Path | None = None) -> tuple[str, str]:
    """Read immutable ``pull_request.base.sha`` and ``head.sha`` from ``GITHUB_EVENT_PATH``.

    Args:
        event_path: Optional path to the GitHub Actions event JSON file.

    Returns:
        Tuple ``(base_sha, head_sha)``.

    Raises:
        RuntimeError: If the event file is missing or lacks either SHA.
    """
    raw_path = event_path or (
        Path(os.environ["GITHUB_EVENT_PATH"]) if os.environ.get("GITHUB_EVENT_PATH") else None
    )
    if raw_path is None or not raw_path.is_file():
        raise RuntimeError("GITHUB_EVENT_PATH is missing; cannot derive immutable PR base/head SHAs")
    payload = json.loads(raw_path.read_text(encoding="utf-8"))
    pr = payload.get("pull_request") or {}
    base_sha = str(pr.get("base", {}).get("sha") or "").strip()
    head_sha = str(pr.get("head", {}).get("sha") or "").strip()
    if not base_sha or not head_sha:
        raise RuntimeError("pull_request.base.sha or pull_request.head.sha missing in GITHUB_EVENT_PATH")
    return base_sha, head_sha


def resolve_git_diff_range(
    base_ref: str | None,
    head_ref: str | None,
    repo_root: Path = REPO_ROOT,
) -> tuple[str, str | None]:
    """Resolve effective ``(base_sha, head_sha)`` for rename-aware diffing.

    Supports ``--base empty`` (git empty tree), root commits with no parents, and explicit
    base/head commits. Raises ``RuntimeError`` when a requested ref or default ``origin/main`` /
    ``main`` cannot be resolved.

    Args:
        base_ref: Base git ref, ``"empty"``, or ``None`` to auto-detect ``origin/main`` / ``main``.
        head_ref: Head git ref, or ``None`` to diff against the working tree.
        repo_root: Repository root directory.

    Returns:
        Tuple ``(effective_base, resolved_head_or_none)``.
    """
    target_head = head_ref or "HEAD"
    if not _git_ref_exists(target_head, repo_root):
        raise RuntimeError(f"Git head revision {target_head!r} does not exist in {repo_root}")

    if base_ref == "empty":
        return EMPTY_TREE_SHA, head_ref

    chosen_base = base_ref
    if chosen_base is None:
        if _git_ref_exists("origin/main", repo_root):
            chosen_base = "origin/main"
        elif _git_ref_exists("main", repo_root):
            chosen_base = "main"
        elif not _git_has_parents(target_head, repo_root):
            log.info("HEAD is a root commit with no origin/main or main; comparing against empty tree")
            return EMPTY_TREE_SHA, head_ref
        else:
            raise RuntimeError(
                "Neither 'origin/main' nor 'main' exists locally; pass --base <ref> or --base empty."
            )

    if chosen_base == EMPTY_TREE_SHA:
        return EMPTY_TREE_SHA, head_ref

    if not _git_ref_exists(chosen_base, repo_root):
        raise RuntimeError(f"Git base revision {chosen_base!r} does not exist locally (fetch full history?)")

    mb = _run_git(["merge-base", chosen_base, target_head], repo_root)
    if mb.returncode != 0:
        raise RuntimeError(
            f"git merge-base {chosen_base!r} {target_head!r} failed (exit {mb.returncode}); "
            "ensure repository history is fetched (fetch-depth: 0)"
        )
    effective_base = mb.stdout.decode("utf-8").strip()
    if not effective_base:
        raise RuntimeError(f"git merge-base returned empty output for {chosen_base!r} and {target_head!r}")
    return effective_base, head_ref


def get_git_changed_files(
    base_ref: str,
    head_ref: str | None = None,
    repo_root: Path = REPO_ROOT,
) -> tuple[str, list[ChangedFile]]:
    """Return effective base SHA and rename-aware NUL-delimited changed file entries.

    Args:
        base_ref: Base git revision (or ``"empty"``).
        head_ref: Optional head git revision; when ``None``, diffs against the working tree.
        repo_root: Repository root directory.

    Returns:
        Tuple ``(effective_base_sha, changed_files)``.

    Raises:
        RuntimeError: If git fails or outputs a malformed diff stream.
    """
    effective_base, resolved_head = resolve_git_diff_range(base_ref, head_ref, repo_root=repo_root)
    diff_args = ["diff", "--name-status", "-M", "-z", effective_base]
    if resolved_head is not None:
        diff_args.append(resolved_head)
    proc = _run_git(diff_args, repo_root)
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed (exit {proc.returncode}): {stderr}")
    entries = parse_name_status_z(proc.stdout)
    log.info(
        "found %d changed file(s) from %s to %s",
        len(entries),
        effective_base[:12],
        resolved_head or "working-tree",
    )
    return effective_base, entries


def read_git_blob(rev: str, rel_path: str, repo_root: Path = REPO_ROOT) -> str | None:
    """Read UTF-8 file text at a specific git revision, returning ``None`` for the empty tree.

    Args:
        rev: Git commit/tree SHA or ref.
        rel_path: Repository-relative POSIX path.
        repo_root: Repository root directory.

    Returns:
        Decoded UTF-8 string, or ``None`` if ``rev`` is the empty tree.

    Raises:
        RuntimeError: If ``git show`` fails to read the expected blob.
    """
    if rev == EMPTY_TREE_SHA:
        return None
    proc = _run_git(["show", f"{rev}:{rel_path}"], repo_root)
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git show {rev}:{rel_path} failed (exit {proc.returncode}): {stderr}")
    return proc.stdout.decode("utf-8")


def _docstring_node(
    node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
) -> ast.Expr | None:
    if (
        node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    ):
        return node.body[0]
    return None


def _node_header_start(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    if node.decorator_list:
        return min(d.lineno for d in node.decorator_list)
    return node.lineno


def _node_header_end(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    doc = _docstring_node(node)
    if doc is not None:
        return doc.end_lineno or doc.lineno
    if node.body:
        first_stmt = node.body[0]
        return max(node.lineno, first_stmt.lineno - 1)
    return node.end_lineno or node.lineno


def _iter_control_flow_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """Return nested statement blocks of control-flow statements where public defs may appear."""
    if isinstance(stmt, ast.If):
        return [stmt.body, stmt.orelse]
    if isinstance(stmt, (ast.Try, ast.TryStar)):
        return [stmt.body, *[h.body for h in stmt.handlers], stmt.orelse, stmt.finalbody]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return [stmt.body]
    if isinstance(stmt, ast.Match):
        return [case.body for case in stmt.cases]
    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
        return [stmt.body, stmt.orelse]
    return []


def _strip_nested_defs(stmts: list[ast.stmt]) -> list[ast.stmt]:
    """Return shallow copies of statements with child classes/functions stripped from class bodies."""
    cleaned: list[ast.stmt] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if _iter_control_flow_blocks(stmt):
            cloned = copy.deepcopy(stmt)
            if isinstance(cloned, ast.If):
                cloned.body = _strip_nested_defs(cloned.body)
                cloned.orelse = _strip_nested_defs(cloned.orelse)
            elif isinstance(cloned, (ast.Try, ast.TryStar)):
                cloned.body = _strip_nested_defs(cloned.body)
                for handler in cloned.handlers:
                    handler.body = _strip_nested_defs(handler.body)
                cloned.orelse = _strip_nested_defs(cloned.orelse)
                cloned.finalbody = _strip_nested_defs(cloned.finalbody)
            elif isinstance(cloned, (ast.With, ast.AsyncWith)):
                cloned.body = _strip_nested_defs(cloned.body)
            elif isinstance(cloned, ast.Match):
                for case in cloned.cases:
                    case.body = _strip_nested_defs(case.body)
            elif isinstance(cloned, (ast.For, ast.AsyncFor, ast.While)):
                cloned.body = _strip_nested_defs(cloned.body)
                cloned.orelse = _strip_nested_defs(cloned.orelse)
            cleaned.append(cloned)
        else:
            cleaned.append(stmt)
    return cleaned


def _class_own_fingerprint(cls: ast.ClassDef) -> str:
    # Strip child methods and nested classes so editing one method does not mark the class header changed.
    shallow = copy.copy(cls)
    shallow.body = _strip_nested_defs(cls.body)
    return ast.dump(shallow, include_attributes=False)


def extract_python_public_symbols(source: str) -> dict[str, list[PythonSymbol]]:
    """Extract all public Python symbols (module, classes, functions, methods) from source text.

    Recurses into module-level and class-level control-flow blocks (``if``, ``try``, ``with``,
    ``match``, ``for``, ``while``) and preserves multiple declarations sharing a qualified name
    (for example ``if``/``else`` platform branches). Private symbols (leading ``_``) are excluded.

    Args:
        source: Python source text.

    Returns:
        Mapping from qualified symbol name (or ``"<module>"``) to lists of :class:`PythonSymbol`.
    """
    tree = ast.parse(source)
    symbols: dict[str, list[PythonSymbol]] = {}

    def _add(sym: PythonSymbol) -> None:
        symbols.setdefault(sym.key, []).append(sym)

    mod_doc = _docstring_node(tree)
    mod_doc_text = ast.get_docstring(tree, clean=False)
    mod_end = (mod_doc.end_lineno or mod_doc.lineno) if mod_doc is not None else 1
    _add(
        PythonSymbol(
            key="<module>",
            fingerprint=repr(mod_doc_text),
            header_start=1,
            header_end=mod_end,
            full_end=mod_end,
        )
    )

    def _visit_body(stmts: list[ast.stmt], prefix: str) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                if stmt.name.startswith("_"):
                    continue
                qname = f"{prefix}.{stmt.name}" if prefix else stmt.name
                _add(
                    PythonSymbol(
                        key=qname,
                        fingerprint=_class_own_fingerprint(stmt),
                        header_start=_node_header_start(stmt),
                        header_end=_node_header_end(stmt),
                        full_end=stmt.end_lineno or stmt.lineno,
                    )
                )
                _visit_body(stmt.body, qname)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name.startswith("_"):
                    continue
                qname = f"{prefix}.{stmt.name}" if prefix else stmt.name
                # A property's setter and deleter reuse the getter's name.
                for decorator in stmt.decorator_list:
                    if (
                        isinstance(decorator, ast.Attribute)
                        and isinstance(decorator.value, ast.Name)
                        and decorator.value.id == stmt.name
                        and decorator.attr in {"setter", "deleter"}
                    ):
                        qname += f" ({decorator.attr})"
                        break
                _add(
                    PythonSymbol(
                        key=qname,
                        fingerprint=ast.dump(stmt, include_attributes=False),
                        header_start=_node_header_start(stmt),
                        header_end=_node_header_end(stmt),
                        full_end=stmt.end_lineno or stmt.lineno,
                    )
                )
            else:
                for block in _iter_control_flow_blocks(stmt):
                    _visit_body(block, prefix)

    _visit_body(tree.body, "")
    return symbols


def find_changed_python_symbols(base_source: str | None, head_source: str) -> list[PythonSymbol]:
    """Determine which public Python symbols in ``head_source`` are new or modified.

    Args:
        base_source: File contents at the base revision, or ``None`` for newly added files.
        head_source: File contents at the head revision.

    Returns:
        List of :class:`PythonSymbol` entries for newly added or modified public symbols.
    """
    head_symbols = extract_python_public_symbols(head_source)
    if base_source is None:
        return [sym for group in head_symbols.values() for sym in group]
    base_symbols = extract_python_public_symbols(base_source)
    changed: list[PythonSymbol] = []
    for key, head_group in head_symbols.items():
        base_counts: dict[str, int] = {}
        for base_sym in base_symbols.get(key, []):
            base_counts[base_sym.fingerprint] = base_counts.get(base_sym.fingerprint, 0) + 1
        for sym in head_group:
            remaining = base_counts.get(sym.fingerprint, 0)
            if remaining > 0:
                base_counts[sym.fingerprint] = remaining - 1
            else:
                changed.append(sym)
    return changed


def _is_d_noqa_comment(comment_text: str, file_level: bool = False) -> bool:
    regex = _FILE_NOQA_RE if file_level else _NOQA_RE
    match = regex.search(comment_text)
    if not match:
        return False
    codes = (match.group(1) or "").strip()
    if not codes:
        return True  # Blanket noqa or ruff-noqa comment suppresses D rules too.
    return bool(_NOQA_D_CODE_RE.search(codes))


def _collect_d_noqa_comments(source: str) -> list[tuple[int, str, bool]]:
    hits: list[tuple[int, str, bool]] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError:
        return hits
    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            continue
        text = tok.string.strip()
        line = tok.start[0]
        is_file = bool(_FILE_NOQA_RE.match(text))
        if _is_d_noqa_comment(text, file_level=is_file):
            hits.append((line, text, is_file))
    return hits


def _python_declaration_spans(source: str) -> list[tuple[str, int, int]]:
    """Return ``(qualified_name, start_line, end_line)`` for every class/function, private included.

    Nested definitions inside function bodies are included too, so every comment can be anchored to
    its innermost enclosing declaration regardless of visibility.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    spans: list[tuple[str, int, int]] = []

    def _visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{prefix}.{child.name}" if prefix else child.name
                spans.append((qname, _node_header_start(child), child.end_lineno or child.lineno))
                _visit(child, qname)
            else:
                _visit(child, prefix)

    _visit(tree, "")
    # Innermost (shortest) span first so the first match is the most specific declaration.
    spans.sort(key=lambda span: (span[2] - span[1], -span[1]))
    return spans


def _collect_anchored_d_noqa_comments(source: str) -> list[tuple[int, str, bool, str]]:
    """Return D-rule noqa comments with the declaration each one belongs to.

    The anchor is the qualified name of the innermost enclosing class or function (public or
    private), ``"<module>"`` for module-level code, or ``"<file>"`` for file-level directives.
    Matching base/head directives by ``(anchor, text)`` keeps an identical directive on one
    declaration from being consumed by, or blamed on, a different declaration.
    """
    spans = _python_declaration_spans(source)
    anchored: list[tuple[int, str, bool, str]] = []
    for line, text, is_file in _collect_d_noqa_comments(source):
        if is_file:
            anchor = "<file>"
        else:
            anchor = next((name for name, start, end in spans if start <= line <= end), "<module>")
        anchored.append((line, text, is_file, anchor))
    return anchored


def check_python_file_docs(
    rel_path: str,
    base_source: str | None,
    head_source: str,
    repo_root: Path = REPO_ROOT,
    python_exe: str | None = None,
) -> list[DocViolation]:
    """Check ruff pydocstyle (``D``, Google convention) on new/changed public Python symbols only.

    Runs ruff with ``--ignore-noqa`` so inline suppressions cannot silence missing docstrings, rejects
    new/changed ``# noqa: D...`` comments, and ignores untouched sibling symbols and private
    docstrings.

    Args:
        rel_path: Repository-relative POSIX path to the Python file.
        base_source: Base revision contents, or ``None`` for newly added files.
        head_source: Head revision contents.
        repo_root: Repository root directory.
        python_exe: Python interpreter with ``ruff`` installed (defaults to ``sys.executable``).

    Returns:
        List of :class:`DocViolation` instances for this file.
    """
    changed = find_changed_python_symbols(base_source, head_source)
    changed_ids = {(s.key, s.header_start) for s in changed}
    changed_keys = {s.key for s in changed}
    all_head_symbols = extract_python_public_symbols(head_source)
    all_non_mod = [s for k, group in all_head_symbols.items() if k != "<module>" for s in group]
    # Prefer the most specific (innermost) symbol enclosing a line.
    all_non_mod.sort(key=lambda s: (s.full_end - s.header_start, -s.header_start))

    violations: list[DocViolation] = []

    # Reject newly inserted or changed-symbol D-rule / blanket noqa suppressions, even when the
    # surrounding declaration's AST did not change.
    # Base directives are matched by (declaration anchor, comment text), never by text alone, so an
    # identical directive added to one declaration cannot consume another declaration's base copy.
    head_noqas = _collect_anchored_d_noqa_comments(head_source)
    base_noqa_counts: dict[tuple[str, str], int] = {}
    if base_source is not None:
        for _, text, _, anchor in _collect_anchored_d_noqa_comments(base_source):
            base_noqa_counts[(anchor, text)] = base_noqa_counts.get((anchor, text), 0) + 1
    for line, text, is_file, anchor in head_noqas:
        owner = next((s for s in all_non_mod if s.header_start <= line <= s.full_end), None)
        owner_changed = owner is not None and (owner.key, owner.header_start) in changed_ids
        prev = base_noqa_counts.get((anchor, text), 0)
        if prev > 0 and not owner_changed and not (is_file and "<module>" in changed_keys):
            base_noqa_counts[(anchor, text)] = prev - 1
            log.debug("kept pre-existing noqa in %s:%d (anchor %s)", rel_path, line, anchor)
            continue
        if is_file or owner is not None or base_source is None:
            symbol_name = owner.key if owner is not None else "<file>"
            log.warning(
                "rejected inline noqa doc-rule suppression in %s:%d (%s)", rel_path, line, symbol_name
            )
            violations.append(
                DocViolation(
                    file_path=rel_path,
                    line=line,
                    code="no-noqa-d",
                    symbol=symbol_name,
                    message="Inline noqa comments cannot suppress pydocstyle (D) doc-comment checks.",
                )
            )
            if owner is not None and (owner.key, owner.header_start) not in changed_ids:
                changed.append(owner)
                changed_ids.add((owner.key, owner.header_start))
                changed_keys.add(owner.key)

    if not changed:
        return violations

    exe = python_exe or sys.executable
    config = repo_root / "core" / "pyproject.toml"
    proc = subprocess.run(
        [
            exe,
            "-m",
            "ruff",
            "check",
            "--config",
            str(config),
            "--select",
            "D",
            "--ignore-noqa",
            "--output-format",
            "json",
            "--stdin-filename",
            rel_path,
            "-",
        ],
        cwd=repo_root,
        input=head_source.encode("utf-8"),
        capture_output=True,
    )
    if proc.returncode not in (0, 1):
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ruff check failed on {rel_path} (exit {proc.returncode}): {stderr}")

    diagnostics = json.loads(proc.stdout.decode("utf-8") or "[]")
    all_non_mod_header = sorted(all_non_mod, key=lambda s: (s.header_end - s.header_start, -s.header_start))
    mod_syms = all_head_symbols.get("<module>", [])
    mod_sym = mod_syms[0] if mod_syms else None
    for diag in diagnostics:
        code = str(diag.get("code") or "")
        if not code.startswith("D"):
            continue
        row = int(diag.get("location", {}).get("row", 1))
        message = str(diag.get("message") or "")

        if code == "D100":
            if "<module>" in changed_keys:
                violations.append(DocViolation(rel_path, row, code, "<module>", message))
            continue

        # Check if diagnostic belongs to a public class/function/method header or docstring.
        matched_sym = next((s for s in all_non_mod_header if s.header_start <= row <= s.header_end), None)
        if matched_sym is not None:
            if (matched_sym.key, matched_sym.header_start) in changed_ids:
                violations.append(DocViolation(rel_path, row, code, matched_sym.key, message))
            continue

        # Otherwise check if diagnostic is on the module docstring itself (not on a private function!).
        if mod_sym is not None and mod_sym.fingerprint != "None" and 1 <= row <= mod_sym.header_end:
            if "<module>" in changed_keys:
                violations.append(DocViolation(rel_path, row, code, "<module>", message))
            continue
        # Diagnostics on private functions/classes/methods or untouched symbols are intentionally ignored.

    return sorted(violations, key=lambda v: (v.line, v.symbol, v.code))


def run_python_doc_lint(
    py_files: list[str],
    repo_root: Path = REPO_ROOT,
    python_exe: str | None = None,
) -> int:
    """Check full public docstrings on an explicit list of Python files (no base diff).

    Args:
        py_files: Repository-relative Python file paths to lint.
        repo_root: Repository root directory.
        python_exe: Python interpreter with ``ruff`` installed; defaults to ``sys.executable``.

    Returns:
        0 when all files pass, 1 when any violation is found.
    """
    all_violations: list[DocViolation] = []
    for rel in py_files:
        head_text = (repo_root / rel).read_text(encoding="utf-8")
        all_violations.extend(
            check_python_file_docs(rel, None, head_text, repo_root=repo_root, python_exe=python_exe)
        )
    for v in all_violations:
        print(f"{v.file_path}:{v.line}: {v.code} [{v.symbol}] {v.message}")
    return 1 if all_violations else 0


def run_ts_doc_checks(
    ts_payloads: list[dict[str, str | None]],
    repo_root: Path = REPO_ROOT,
) -> list[DocViolation]:
    """Run ``app/scripts/check-ts-docs.mts`` on a batch of changed TypeScript files.

    Args:
        ts_payloads: List of ``{"filePath", "baseSource", "headSource"}`` dicts (``filePath``
            relative to ``app/``).
        repo_root: Repository root directory.

    Returns:
        List of :class:`DocViolation` instances reported by the TypeScript checker.

    Raises:
        RuntimeError: If Node is unavailable or ``check-ts-docs.mts`` crashes.
    """
    if not ts_payloads:
        return []
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node not found on PATH; cannot run TypeScript doc-comment check")
    script = repo_root / "app" / "scripts" / "check-ts-docs.mts"
    proc = subprocess.run(
        [node, str(script), "--stdin-json"],
        cwd=repo_root / "app",
        input=json.dumps(ts_payloads).encode("utf-8"),
        capture_output=True,
    )
    # Node also exits 1 on an uncaught exception. Only a nonempty report means lint findings.
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    failure = f"check-ts-docs.mts failed (exit {proc.returncode}): {stderr}"
    if proc.returncode not in (0, 1):
        raise RuntimeError(failure)
    try:
        raw = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"{failure} (invalid JSON report)") from exc
    if not isinstance(raw, list) or bool(raw) != (proc.returncode == 1):
        raise RuntimeError(f"{failure} (report inconsistent with exit status)")
    return [
        DocViolation(
            file_path=f"app/{item['filePath']}",
            line=int(item["line"]),
            code=str(item["ruleId"]),
            symbol=str(item["symbol"]),
            message=str(item["message"]),
        )
        for item in raw
    ]


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for symbol-level changed-files doc-comment checking.

    Args:
        argv: Optional command-line argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Process exit code (0 when all new/changed public symbols pass, non-zero otherwise).
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(
        description="Lint doc comments on new or changed public Python and TypeScript symbols."
    )
    parser.add_argument(
        "--base",
        help=(
            "Git base ref to diff against (or 'empty' for a root commit; "
            "defaults to origin/main or main locally)."
        ),
    )
    parser.add_argument(
        "--head",
        help="Optional git head ref to diff against --base (defaults to working tree locally).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        help="Explicit file paths to check (all public symbols when --base is omitted).",
    )
    parser.add_argument(
        "--ruff-python",
        help="Python executable with ruff installed (default: current Python).",
    )
    args = parser.parse_args(argv)

    effective_base: str | None = None
    head_ref: str | None = args.head

    if args.files is not None:
        if args.base:
            effective_base, head_ref = resolve_git_diff_range(args.base, args.head)
        entries = [ChangedFile(status="M", old_path=p, new_path=p) for p in args.files]
        require_on_disk = head_ref is None
    elif args.base:
        effective_base, entries = get_git_changed_files(args.base, head_ref=args.head)
        require_on_disk = head_ref is None
    else:
        event_name = os.environ.get("GITHUB_EVENT_NAME", "")
        if event_name == "pull_request":
            base_sha, head_sha = resolve_pr_event_shas()
            effective_base, entries = get_git_changed_files(base_sha, head_ref=head_sha)
            head_ref = head_sha
            require_on_disk = False
        elif event_name:
            log.info("event %s is not pull_request; skipping changed-files doc lint", event_name)
            return 0
        else:
            effective_base, head_ref = resolve_git_diff_range(None, args.head)
            effective_base, entries = get_git_changed_files(effective_base, head_ref=head_ref)
            require_on_disk = head_ref is None

    py_entries, ts_entries = filter_changed_targets(entries, require_on_disk=require_on_disk)
    if not py_entries and not ts_entries:
        log.info("no changed Python or TypeScript source files require doc-comment checks")
        return 0

    violations: list[DocViolation] = []

    def _load_pair(entry: ChangedFile) -> tuple[str | None, str]:
        if head_ref is not None:
            head_text = read_git_blob(head_ref, entry.new_path)
            assert head_text is not None
        else:
            head_text = (REPO_ROOT / entry.new_path).read_text(encoding="utf-8")
        if effective_base is None or entry.old_path is None or effective_base == EMPTY_TREE_SHA:
            base_text: str | None = None
        else:
            if args.files is not None:
                # For explicit --files + --base, a newly added file will not exist at effective_base.
                proc = _run_git(["cat-file", "-e", f"{effective_base}:{entry.old_path}"], REPO_ROOT)
                base_text = read_git_blob(effective_base, entry.old_path) if proc.returncode == 0 else None
            else:
                base_text = read_git_blob(effective_base, entry.old_path)
        return base_text, head_text

    if py_entries:
        log.info("checking %d changed Python source file(s)", len(py_entries))
        for entry in py_entries:
            base_text, head_text = _load_pair(entry)
            violations.extend(
                check_python_file_docs(
                    entry.new_path,
                    base_text,
                    head_text,
                    repo_root=REPO_ROOT,
                    python_exe=args.ruff_python,
                )
            )

    if ts_entries:
        log.info("checking %d changed TypeScript source file(s)", len(ts_entries))
        payloads: list[dict[str, str | None]] = []
        for entry in ts_entries:
            base_text, head_text = _load_pair(entry)
            payloads.append(
                {
                    "filePath": entry.new_path.removeprefix("app/"),
                    "baseSource": base_text,
                    "headSource": head_text,
                }
            )
        violations.extend(run_ts_doc_checks(payloads))

    for v in violations:
        print(f"{v.file_path}:{v.line}: {v.code} [{v.symbol}] {v.message}")

    if violations:
        log.error("doc-comment check failed with %d violation(s)", len(violations))
        return 1
    log.info("doc-comment check passed (%d Python, %d TypeScript file(s))", len(py_entries), len(ts_entries))
    return 0


if __name__ == "__main__":
    sys.exit(main())
