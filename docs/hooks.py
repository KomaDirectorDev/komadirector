"""MkDocs hooks for generating Python API pages, wiring TypeDoc App API nav, and resolving repo links.

Keeps generated Python API pages virtual (using ``File.generated``) so no stub files are committed,
requires TypeDoc's generated App API under ``docs/api/app/`` to be present, and resolves links to
existing repository files outside ``docs/`` to GitHub URLs while leaving broken links intact so
``mkdocs build --strict`` fails on broken references.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mkdocs.config.defaults import MkDocsConfig
    from mkdocs.structure.files import Files
    from mkdocs.structure.pages import Page

log = logging.getLogger("mkdocs.hooks.komadirector")

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
CORE_SRC = REPO_ROOT / "core" / "src" / "komadirector"
PLUGINS_DIR = REPO_ROOT / "plugins"
APP_API_DIR = DOCS_DIR / "api" / "app"

PLUGIN_LABELS: dict[str, str] = {
    "acp": "ACP",
    "builtin": "Built-in",
    "comfyui": "ComfyUI",
    "fake": "Fake",
    "gemini": "Gemini",
    "waifu2x": "Waifu2x",
    "webcodecs": "WebCodecs",
}

CORE_SECTION_LABELS: dict[str, str] = {
    "api": "HTTP & WebSocket API",
    "assistant": "Assistant (ACP / MCP)",
    "plugins": "Plugin Contract & Runners",
    "project": "Project Model & Operations",
}

_FENCE_RE = re.compile(r"^(```|~~~)")
_INLINE_CODE_OR_LINK_RE = re.compile(
    r"(?P<code>`[^`]*`)"
    r"|(?P<prefix>!?\[(?:`[^`]*`|[^\]`])*\])\((?P<target>[^)\s]+)(?P<title>\s+[^)]*)?\)"
)
_EMPTY_REF_BRACKETS_RE = re.compile(r"(?P<code>`[^`]*`)|(?P<brackets>(?:\[\]){2,})")
_ATX_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_SETEXT_UNDERLINE_RE = re.compile(r"^\s{0,3}(?:=+|-+)\s*$")
_ATTR_LIST_ID_RE = re.compile(r"\{[^}]*#([^\s}]+)[^}]*\}")
_HTML_ANCHOR_ID_RE = re.compile(
    r"""<(?:a|h[1-6]|div|span|section)\b[^>]*\b(?:id|name)=["']([^"']+)["']""",
    re.IGNORECASE,
)
_LINE_ANCHOR_RE = re.compile(r"^L(\d+)(?:-L(\d+))?$")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_CODE_RE = re.compile(r"`([^`]*)`")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_EMPHASIS_RE = re.compile(r"(\*\*|__|~~|\*)")


def _is_within(path: Path, root: Path) -> bool:
    """Return ``True`` when ``path`` resolves inside ``root`` (blocks symlink/junction escapes)."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _is_reparse_point(path: Path) -> bool:
    """Return ``True`` when ``path`` is a symlink or Windows NTFS directory junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def validate_docs_tree(docs_dir: Path, repo_root: Path = REPO_ROOT) -> None:
    """Verify no file, symlink, or directory junction under ``docs_dir`` escapes the repo.

    Walks ``docs_dir`` with ``os.scandir`` (without following Windows junctions or symlinks)
    so an escaping junction is caught before MkDocs's ``os.walk(..., followlinks=True)``
    can traverse or copy files outside ``docs_dir`` / ``repo_root``.

    Args:
        docs_dir: Documentation source directory configured for MkDocs.
        repo_root: Repository root directory that all documentation paths must stay within.

    Raises:
        ValueError: If ``docs_dir`` or any entry beneath it resolves outside ``docs_dir`` or
            ``repo_root``.
    """
    resolved_repo = repo_root.resolve()
    resolved_docs = docs_dir.resolve()
    if not _is_within(resolved_docs, resolved_repo):
        raise ValueError("docs_dir resolves outside the repository boundary")

    visited: set[Path] = {resolved_docs}

    def _scan(current: Path) -> None:
        with os.scandir(current) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                entry_path = Path(entry.path)
                rel = entry_path.relative_to(resolved_docs).as_posix()
                if not (_is_within(entry_path, resolved_docs) and _is_within(entry_path, resolved_repo)):
                    log.warning("Blocked docs path escaping repository boundary: %s", rel)
                    raise ValueError(f"Docs path '{rel}' resolves outside the repository boundary")
                if _is_reparse_point(entry_path):
                    target = entry_path.resolve()
                    if target.is_dir() and target not in visited:
                        visited.add(target)
                        _scan(entry_path)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    target = entry_path.resolve()
                    if target not in visited:
                        visited.add(target)
                        _scan(entry_path)

    _scan(resolved_docs)


def filter_files_within_repo(files: Files, docs_dir: Path, repo_root: Path = REPO_ROOT) -> Files:
    """Remove any ``docs_dir`` file whose resolved path escapes ``docs_dir`` or ``repo_root``.

    Theme assets (whose ``src_dir`` is outside ``docs_dir``) and virtual generated files
    (``abs_src_path is None``) are left untouched.

    Args:
        files: MkDocs file collection gathered for the build.
        docs_dir: Documentation source directory configured for MkDocs.
        repo_root: Repository root directory boundary.

    Returns:
        The filtered ``files`` collection.
    """
    resolved_docs = docs_dir.resolve()
    resolved_repo = repo_root.resolve()
    removed = 0
    for file in list(files):
        if file.abs_src_path is None or file.src_dir is None:
            continue
        if Path(file.src_dir).resolve() != resolved_docs:
            continue
        src_path = Path(file.abs_src_path)
        if not (_is_within(src_path, resolved_docs) and _is_within(src_path, resolved_repo)):
            log.warning("Excluding file outside repository boundary: %s", file.src_uri)
            files.remove(file)
            removed += 1
    if removed:
        log.info("Filtered %d out-of-repo file(s) from MkDocs file collection", removed)
    return files


def github_heading_slug(heading_text: str) -> str:
    """Convert a Markdown heading string into its GitHub anchor slug.

    Args:
        heading_text: Raw heading text (without leading ``#`` markers).

    Returns:
        Lowercase GitHub-compatible anchor identifier.
    """
    text = _ATTR_LIST_ID_RE.sub("", heading_text)
    text = _MD_IMAGE_RE.sub(r"\1", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_CODE_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _MD_EMPHASIS_RE.sub("", text)
    text = text.strip().lower()
    kept = "".join(ch for ch in text if ch.isalnum() or ch in (" ", "-", "_"))
    return kept.replace(" ", "-")


def extract_github_markdown_anchors(markdown: str) -> set[str]:
    """Extract GitHub heading slugs and explicit HTML/attr-list anchor IDs from Markdown.

    Skips headings inside fenced code blocks and deduplicates repeated heading slugs with
    GitHub's ``-1``, ``-2``, ... suffixing scheme.

    Args:
        markdown: Raw Markdown file contents.

    Returns:
        Set of lowercase anchor identifiers valid for ``#fragment`` links to the file.
    """
    anchors: set[str] = set()
    slug_counts: dict[str, int] = {}
    in_fence = False
    fence_marker = ""
    lines = markdown.splitlines()

    def _add_heading(raw_heading: str) -> None:
        for explicit in _ATTR_LIST_ID_RE.findall(raw_heading):
            anchors.add(explicit.strip().lower())
        base = github_heading_slug(raw_heading)
        if not base:
            return
        count = slug_counts.get(base, 0)
        slug_counts[base] = count + 1
        anchors.add(base if count == 0 else f"{base}-{count}")

    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        fence = _FENCE_RE.match(stripped)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            continue
        if in_fence:
            continue

        for explicit_id in _HTML_ANCHOR_ID_RE.findall(line):
            anchors.add(explicit_id.strip().lower())

        atx = _ATX_HEADING_RE.match(line)
        if atx:
            _add_heading(atx.group(1))
            continue

        if (
            idx + 1 < len(lines)
            and stripped
            and not stripped.startswith((">", "-", "*", "+"))
            and _SETEXT_UNDERLINE_RE.match(lines[idx + 1])
        ):
            _add_heading(line)

    return anchors


def _get_git_tracked_paths(repo_root: Path) -> tuple[set[str], set[str]] | None:
    """Return ``(tracked_files, tracked_dirs)`` for a git repository, or ``None`` if not a git repo."""
    if not (repo_root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "-z"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        log.warning("git ls-files failed (exit %d); cannot verify tracked repo link targets", proc.returncode)
        return set(), set()
    tracked_files = {p for p in proc.stdout.decode("utf-8").split("\0") if p}
    tracked_dirs: set[str] = set()
    for rel in tracked_files:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            tracked_dirs.add("/".join(parts[:i]))
    return tracked_files, tracked_dirs


def _validate_link_fragment(
    resolved: Path,
    rel_posix: str,
    fragment: str,
    page_src_path: str,
) -> bool:
    """Return ``True`` when ``fragment`` is a valid GitHub anchor for ``resolved``."""
    if not fragment:
        log.warning("Empty fragment in link to '%s' from '%s'", rel_posix, page_src_path)
        return False
    if resolved.is_dir():
        log.warning(
            "Directory link '%s#%s' from '%s' cannot target an anchor",
            rel_posix,
            fragment,
            page_src_path,
        )
        return False

    line_match = _LINE_ANCHOR_RE.match(fragment)
    if line_match:
        start_line = int(line_match.group(1))
        end_line = int(line_match.group(2)) if line_match.group(2) else start_line
        total_lines = len(resolved.read_text(encoding="utf-8", errors="replace").splitlines())
        if start_line < 1 or end_line < start_line or end_line > total_lines:
            log.warning(
                "Line anchor '#%s' out of range for '%s' (%d lines) referenced from '%s'",
                fragment,
                rel_posix,
                total_lines,
                page_src_path,
            )
            return False
        return True

    if resolved.suffix.lower() in {".md", ".markdown"}:
        decoded = urllib.parse.unquote(fragment).lower()
        anchors = extract_github_markdown_anchors(resolved.read_text(encoding="utf-8", errors="replace"))
        if decoded not in anchors:
            log.warning(
                "Anchor '#%s' not found in '%s' referenced from '%s'",
                fragment,
                rel_posix,
                page_src_path,
            )
            return False
        return True

    log.warning(
        "Unsupported anchor '#%s' on non-Markdown file '%s' referenced from '%s'",
        fragment,
        rel_posix,
        page_src_path,
    )
    return False


def discover_python_modules(
    package_dir: Path,
    package_name: str,
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Return sorted public dotted module names inside a Python package directory.

    Confines discovery to resolved paths inside both ``package_dir`` and ``repo_root`` so
    symlinks or directory junctions cannot escape the repository.

    Args:
        package_dir: Root directory of the Python package (containing ``__init__.py``).
        package_name: Top-level importable package name (for example ``komadirector``).
        repo_root: Repository root directory that all discovered paths must stay within.

    Returns:
        Sorted list of dotted module paths excluding private modules (leading ``_``) and
        ``__main__``.
    """
    modules: list[str] = []
    if not package_dir.is_dir() or not _is_within(package_dir, repo_root):
        return modules
    resolved_pkg = package_dir.resolve()

    def _walk(current: Path) -> None:
        for child in sorted(current.iterdir()):
            if child.name.startswith("_"):
                continue
            if not (_is_within(child, resolved_pkg) and _is_within(child, repo_root)):
                log.warning("skipping path outside repository boundary during docs discovery: %s", child.name)
                continue
            if child.is_dir():
                if (child / "__init__.py").is_file() and _is_within(child / "__init__.py", repo_root):
                    _walk(child)
            elif child.is_file() and child.suffix == ".py":
                rel = child.resolve().relative_to(resolved_pkg)
                parts = rel.with_suffix("").parts
                if not any(part.startswith("_") for part in parts):
                    modules.append(".".join((package_name, *parts)))

    _walk(resolved_pkg)
    return sorted(set(modules))


def discover_plugin_packages(
    plugins_dir: Path = PLUGINS_DIR,
    repo_root: Path = REPO_ROOT,
) -> list[tuple[str, str, list[str]]]:
    """Discover built-in and opt-in plugin packages under ``plugins/``.

    Confines discovery strictly inside ``plugins_dir`` and ``repo_root``.

    Args:
        plugins_dir: Directory containing plugin subprojects.
        repo_root: Repository root directory that all discovered paths must stay within.

    Returns:
        Sorted list of ``(plugin_dir_name, python_package_name, module_list)`` tuples.
    """
    found: list[tuple[str, str, list[str]]] = []
    if not plugins_dir.is_dir() or not _is_within(plugins_dir, repo_root):
        return found
    for plugin_dir in sorted(plugins_dir.iterdir()):
        if not (_is_within(plugin_dir, plugins_dir) and _is_within(plugin_dir, repo_root)):
            continue
        src_dir = plugin_dir / "src"
        if not src_dir.is_dir() or not _is_within(src_dir, repo_root):
            continue
        for pkg_dir in sorted(src_dir.iterdir()):
            init_file = pkg_dir / "__init__.py"
            if (
                pkg_dir.is_dir()
                and _is_within(pkg_dir, repo_root)
                and init_file.is_file()
                and _is_within(init_file, repo_root)
            ):
                modules = discover_python_modules(pkg_dir, pkg_dir.name, repo_root=repo_root)
                found.append((plugin_dir.name, pkg_dir.name, modules))
    return found


def _core_nav_and_pages() -> tuple[list[Any], dict[str, str]]:
    """Build Core API navigation entries and virtual markdown page contents."""
    modules = discover_python_modules(CORE_SRC, "komadirector")
    top_level: list[str] = []
    subpackages: dict[str, list[str]] = {}
    for mod in modules:
        parts = mod.split(".")
        if len(parts) == 2:
            top_level.append(mod)
        else:
            subpackages.setdefault(parts[1], []).append(mod)

    pages: dict[str, str] = {}
    nav: list[Any] = [{"Overview": "api/core/index.md"}]

    overview_lines = [
        "# Core API",
        "",
        "API reference for the Python core sidecar (`komadirector`), generated from source docstrings.",
        "",
        "## Core modules",
        "",
    ]
    for mod in top_level:
        short = mod.split(".")[-1]
        uri = f"api/core/{short}.md"
        pages[uri] = f"# `{mod}`\n\n::: {mod}\n"
        nav.append({short: uri})
        overview_lines.append(f"- [`{mod}`]({short}.md)")

    for subpkg in sorted(subpackages):
        label = CORE_SECTION_LABELS.get(subpkg, subpkg)
        sub_nav: list[Any] = []
        overview_lines.extend(["", f"## {label} (`komadirector.{subpkg}`)", ""])
        for mod in subpackages[subpkg]:
            short = mod.split(".")[-1]
            uri = f"api/core/{subpkg}/{short}.md"
            pages[uri] = f"# `{mod}`\n\n::: {mod}\n"
            sub_nav.append({short: uri})
            overview_lines.append(f"- [`{mod}`]({subpkg}/{short}.md)")
        nav.append({label: sub_nav})

    pages["api/core/index.md"] = "\n".join(overview_lines) + "\n"
    return nav, pages


def _plugins_nav_and_pages() -> tuple[list[Any], dict[str, str]]:
    """Build Plugin API navigation entries and virtual markdown page contents."""
    plugins = discover_plugin_packages()
    pages: dict[str, str] = {}
    nav: list[Any] = [{"Overview": "api/plugins/index.md"}]

    overview_lines = [
        "# Plugin API",
        "",
        "API reference for built-in and opt-in KomaDirector plugins, generated from source docstrings.",
        "",
    ]
    for dir_name, pkg_name, modules in plugins:
        label = PLUGIN_LABELS.get(dir_name, dir_name)
        pkg_nav: list[Any] = []
        pkg_index_uri = f"api/plugins/{dir_name}/index.md"
        pkg_index_lines = [f"# {label} (`{pkg_name}`)", "", f"::: {pkg_name}", "", "## Modules", ""]
        pkg_nav.append({"Overview": pkg_index_uri})
        overview_lines.append(f"- [{label} (`{pkg_name}`)]({dir_name}/index.md)")
        for mod in modules:
            short = mod.split(".")[-1]
            uri = f"api/plugins/{dir_name}/{short}.md"
            pages[uri] = f"# `{mod}`\n\n::: {mod}\n"
            pkg_nav.append({short: uri})
            pkg_index_lines.append(f"- [`{mod}`]({short}.md)")
        pages[pkg_index_uri] = "\n".join(pkg_index_lines) + "\n"
        nav.append({label: pkg_nav})

    pages["api/plugins/index.md"] = "\n".join(overview_lines) + "\n"
    return nav, pages


def _build_app_api_nav(app_dir: Path, repo_root: Path = REPO_ROOT) -> list[Any]:
    """Build MkDocs nav entries for TypeDoc-generated markdown under ``docs/api/app/``."""
    index_file = app_dir / "index.md"
    if (
        not index_file.is_file()
        or not _is_within(app_dir, repo_root)
        or not _is_within(index_file, repo_root)
    ):
        raise FileNotFoundError(
            "TypeDoc output docs/api/app/index.md is missing. Run `npm run docs` inside `app/` first."
        )
    resolved_app = app_dir.resolve()

    def _walk_dir(directory: Path, label_prefix: str = "") -> list[Any]:
        entries: list[Any] = []
        idx = directory / "index.md"
        if idx.is_file() and _is_within(idx, resolved_app) and _is_within(idx, repo_root):
            rel = idx.resolve().relative_to(DOCS_DIR.resolve()).as_posix()
            entries.append({"Overview": rel})
        for child in sorted(directory.iterdir()):
            if not (_is_within(child, resolved_app) and _is_within(child, repo_root)):
                continue
            if child.is_file() and child.suffix == ".md" and child.name != "index.md":
                rel = child.resolve().relative_to(DOCS_DIR.resolve()).as_posix()
                entries.append({f"{label_prefix}{child.stem}": rel})
        for child in sorted(directory.iterdir()):
            if not (_is_within(child, resolved_app) and _is_within(child, repo_root)):
                continue
            if child.is_dir():
                if child.name.startswith("@"):
                    # Flatten npm scope directory (e.g. @komadirector/) into direct package entries.
                    entries.extend(_walk_dir(child, label_prefix=f"{child.name}/"))
                else:
                    sub = _walk_dir(child)
                    if sub:
                        entries.append({f"{label_prefix}{child.name}": sub})
        return entries

    return _walk_dir(resolved_app)


def rewrite_repo_links(
    markdown: str,
    page_src_path: str,
    repo_url: str,
    repo_root: Path = REPO_ROOT,
    tracked_paths: tuple[set[str], set[str]] | None = None,
) -> str:
    """Rewrite links to tracked repo files outside ``docs/`` (or excluded dirs) to GitHub URLs.

    Verifies that each target exists on disk, is tracked by git (when ``repo_root`` is a git
    repository, preventing untracked or gitignored files from becoming broken ``main`` links),
    and that any ``#anchor`` fragment matches a heading, explicit HTML ID, or valid line range
    in the target file. Links that fail any check are left untouched (and logged as warnings) so
    ``mkdocs build --strict`` fails on broken references. Links inside fenced code blocks or
    inline code are skipped.

    Args:
        markdown: Raw markdown content of the page.
        page_src_path: Page path relative to ``docs/`` (POSIX separators).
        repo_url: Base GitHub repository URL (for example ``https://github.com/org/repo``).
        repo_root: Repository root directory on disk.
        tracked_paths: Optional precomputed ``(tracked_files, tracked_dirs)`` tuple from git.

    Returns:
        Markdown with valid out-of-site repository links rewritten to GitHub URLs.
    """
    base_url = repo_url.rstrip("/")
    docs_root = (repo_root / "docs").resolve()
    page_dir = (docs_root / page_src_path).parent.resolve()
    excluded_dirs = {(docs_root / name).resolve() for name in ("wireframes",)}
    resolved_tracked = tracked_paths if tracked_paths is not None else _get_git_tracked_paths(repo_root)

    def _replace_match(match: re.Match[str]) -> str:
        if match.group("code") is not None:
            return match.group(0)
        prefix = match.group("prefix")
        raw_target = match.group("target")
        title = match.group("title") or ""
        if raw_target.startswith(("#", "http://", "https://", "mailto:", "file:")):
            return match.group(0)
        target_path, sep, fragment = raw_target.partition("#")
        if not target_path:
            return match.group(0)
        resolved = (page_dir / target_path).resolve()
        try:
            rel_repo = resolved.relative_to(repo_root.resolve())
        except ValueError:
            return match.group(0)
        inside_docs = resolved == docs_root or docs_root in resolved.parents
        inside_excluded = any(resolved == exc or exc in resolved.parents for exc in excluded_dirs)
        if inside_docs and not inside_excluded:
            return match.group(0)
        if not resolved.exists():
            return match.group(0)
        rel_posix = rel_repo.as_posix()
        if resolved_tracked is not None:
            tracked_files, tracked_dirs = resolved_tracked
            is_tracked = rel_posix in tracked_dirs if resolved.is_dir() else rel_posix in tracked_files
            if not is_tracked:
                log.warning(
                    "Repo link target '%s' in '%s' is not tracked in git; leaving link unrewritten",
                    rel_posix,
                    page_src_path,
                )
                return match.group(0)
        if sep and not _validate_link_fragment(resolved, rel_posix, fragment, page_src_path):
            return match.group(0)
        kind = "tree" if resolved.is_dir() else "blob"
        frag = f"{sep}{fragment}" if sep else ""
        return f"{prefix}({base_url}/{kind}/main/{rel_posix}{frag}{title})"

    result: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in markdown.splitlines(keepends=True):
        stripped = line.lstrip()
        fence = _FENCE_RE.match(stripped)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            result.append(line)
            continue
        result.append(line if in_fence else _INLINE_CODE_OR_LINK_RE.sub(_replace_match, line))
    return "".join(result)


def escape_typedoc_array_brackets(markdown: str) -> str:
    """Escape adjacent ``[][]`` outside code blocks so ``mkdocs-autorefs`` ignores TS 2D arrays.

    TypeDoc renders multi-dimensional TypeScript array types such as ``string[][]`` as
    `` `string`[][] ``, which ``mkdocs-autorefs`` otherwise misparses as an empty reference link.

    Args:
        markdown: TypeDoc-generated markdown text.

    Returns:
        Markdown text with bare ``[][]`` sequences escaped outside fenced and inline code.
    """

    def _escape(match: re.Match[str]) -> str:
        if match.group("code") is not None:
            return match.group(0)
        return match.group("brackets").replace("[", r"\[").replace("]", r"\]")

    result: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in markdown.splitlines(keepends=True):
        stripped = line.lstrip()
        fence = _FENCE_RE.match(stripped)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            result.append(line)
            continue
        result.append(line if in_fence else _EMPTY_REF_BRACKETS_RE.sub(_escape, line))
    return "".join(result)


_VIRTUAL_PAGES: dict[str, str] = {}
_TRACKED_PATHS: tuple[set[str], set[str]] | None = None


def on_config(config: MkDocsConfig) -> MkDocsConfig:
    """Populate dynamic navigation sections for Core API, Plugin API, and App API.

    Args:
        config: Loaded MkDocs configuration object.

    Returns:
        Updated MkDocs configuration with populated API navigation trees.
    """
    global _VIRTUAL_PAGES, _TRACKED_PATHS
    core_nav, core_pages = _core_nav_and_pages()
    plugin_nav, plugin_pages = _plugins_nav_and_pages()
    app_nav = _build_app_api_nav(APP_API_DIR)
    _VIRTUAL_PAGES = {**core_pages, **plugin_pages}
    _TRACKED_PATHS = _get_git_tracked_paths(REPO_ROOT)

    replacements: dict[str, list[Any]] = {
        "Core API": core_nav,
        "Plugin API": plugin_nav,
        "App API": app_nav,
    }
    nav = config.get("nav") or []
    for entry in nav:
        if isinstance(entry, dict):
            for key, new_val in replacements.items():
                if key in entry:
                    entry[key] = new_val
    log.info(
        "docs hooks configured: %d virtual python pages, %d app api entries",
        len(_VIRTUAL_PAGES),
        len(app_nav),
    )
    return config


def on_pre_build(config: MkDocsConfig) -> None:
    """Reject symlinks or directory junctions inside ``docs_dir`` escaping the repository.

    Runs before MkDocs collects files via ``os.walk(..., followlinks=True)`` so escaping
    junctions are never traversed or copied into ``site/``.

    Args:
        config: Loaded MkDocs configuration object.

    Raises:
        BuildError: If any path under ``docs_dir`` resolves outside ``docs_dir`` or ``REPO_ROOT``.
    """
    from mkdocs.exceptions import BuildError

    try:
        validate_docs_tree(Path(config["docs_dir"]), repo_root=REPO_ROOT)
    except ValueError as exc:
        raise BuildError(str(exc)) from exc


def on_files(files: Files, config: MkDocsConfig) -> Files:
    """Confine collected ``docs_dir`` files to the repo and inject virtual Python API pages.

    Args:
        files: MkDocs file collection for the current build.
        config: MkDocs configuration object.

    Returns:
        Updated file collection containing only in-repo docs files and virtual API pages.
    """
    from mkdocs.structure.files import File

    filter_files_within_repo(files, Path(config["docs_dir"]), repo_root=REPO_ROOT)
    for src_uri, content in sorted(_VIRTUAL_PAGES.items()):
        files.append(File.generated(config, src_uri, content=content))
    return files


def on_page_markdown(markdown: str, page: Page, config: MkDocsConfig, files: Files) -> str:
    """Resolve valid repo-relative links outside ``docs/`` and normalize TypeDoc array syntax.

    Args:
        markdown: Raw markdown source of the current page.
        page: MkDocs page object being rendered.
        config: MkDocs configuration object.
        files: MkDocs file collection.

    Returns:
        Processed markdown ready for MkDocs rendering.
    """
    text = markdown
    if page.file.src_uri.startswith("api/app/"):
        text = escape_typedoc_array_brackets(text)
    repo_url = config.get("repo_url")
    if not repo_url:
        return text
    return rewrite_repo_links(text, page.file.src_uri, str(repo_url), tracked_paths=_TRACKED_PATHS)
