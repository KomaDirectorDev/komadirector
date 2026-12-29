#!/usr/bin/env python3
"""Path-based CI change filter for GitHub-hosted pull request workflows.

Determines which PR-eligible jobs and steps a pull request needs from the changed paths
between `pull_request.base.sha` and `pull_request.head.sha`. Any non-PR event or
detection error fails safe and enables every PR-eligible output.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

ALL_OUTPUTS = (
    "core",
    "app",
    "site",
    "docs",
    "bundle",
    "ui",
    "e2e",
    "uv_lock",
)

CODE_OUTPUTS = tuple(o for o in ALL_OUTPUTS if o != "site")
APP_ALL = ("app", "docs", "ui", "e2e")

# First matching rule wins for each changed path; final selection is the union.
AREAS: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = (
    ("all", re.compile(r"^(\.github/|core/uv\.lock$|app/package-lock\.json$|LICENSE$)"), ALL_OUTPUTS),
    (
        "core-test",
        re.compile(r"^(mkdocs\.yml|docs/hooks\.py|docs/requirements\.txt|docs/project-format\.md)$"),
        ("core", "site"),
    ),
    ("none", re.compile(r"^docs/(wireframes/|AGENTS\.md$)"), ()),
    ("site", re.compile(r"^(docs/|(app/AGENTS|core/AGENTS)\.md$)"), ("site",)),
    ("none", re.compile(r"^(?!.*/(tests?|fixtures)/).*\.md$"), ()),
    (
        "core-test",
        re.compile(r"^(core/tests/test_[^/]+\.py$|plugins/[^/]+/tests/test_[^/]+\.py$|examples/)"),
        ("core",),
    ),
    ("core-tool", re.compile(r"^core/tools/"), ("core", "bundle")),
    ("core", re.compile(r"^(core|plugins)/"), CODE_OUTPUTS),
    (
        "app-unit",
        re.compile(
            r"^app/(ui/test/unit/([^/]+/)*[^/]+\.test\.ts$|(shell-mock|shell-contract|timeline-frame)/test/)"
        ),
        ("app",),
    ),
    ("app-ui-e2e", re.compile(r"^app/ui/test/(e2e|unit)/"), ("app", "ui")),
    ("app-shell-test", re.compile(r"^app/shell-electron/test/"), ("app",)),
    ("app-render-test", re.compile(r"^app/render-webcodecs/test/"), ("app",)),
    ("app-client-test", re.compile(r"^app/core-client/test/"), ("app", "e2e")),
    ("app-ui", re.compile(r"^app/ui/src/"), ("app", "docs", "ui")),
    (
        "app-shell",
        re.compile(r"^app/shell-electron/(src/(?!core\.ts$)|scripts/|installer/)"),
        ("app", "docs"),
    ),
    (
        "app-typedoc",
        re.compile(r"^app/([^/]+/)?(typedoc|package|tsconfig[^/]*)\.json$"),
        (*APP_ALL, "site"),
    ),
    ("app", re.compile(r"^app/"), APP_ALL),
    ("all", re.compile(r""), ALL_OUTPUTS),
)


def classify_path(path: str) -> tuple[str, tuple[str, ...]]:
    """Return `(area_name, outputs)` for a single repository-relative path."""
    norm = path.replace("\\", "/")
    for name, pattern, needs in AREAS:
        if pattern.search(norm):
            return name, needs
    return "all", ALL_OUTPUTS


def parse_name_status_z(raw: bytes) -> list[str]:
    """Parse `git diff --name-status -M -z` output into a list of affected paths."""
    if not raw:
        return []
    tokens = [t.decode("utf-8") for t in raw.split(b"\x00")]
    if tokens and tokens[-1] == "":
        tokens.pop()
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            raise ValueError("Empty status token in git diff output")
        kind = status[0]
        if kind in ("R", "C"):
            if idx + 1 >= len(tokens):
                raise ValueError(f"Truncated rename/copy record for status {status!r}")
            paths.append(tokens[idx])
            paths.append(tokens[idx + 1])
            idx += 2
        elif kind in ("A", "M", "D", "T", "U"):
            if idx >= len(tokens):
                raise ValueError(f"Truncated path record for status {status!r}")
            paths.append(tokens[idx])
            idx += 1
        else:
            raise ValueError(f"Unsupported git diff status token: {status!r}")
    return paths


def _run_git(args: list[str], cwd: Path) -> bytes:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {err}")
    return proc.stdout


def changed_files_from_event(event_path: Path, repo_root: Path) -> list[str]:
    """Resolve changed paths from a GitHub `pull_request` event payload."""
    payload = json.loads(event_path.read_text(encoding="utf-8"))
    pr = payload.get("pull_request") or {}
    base_sha = str((pr.get("base") or {}).get("sha") or "").strip()
    head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    sha_re = re.compile(r"^[0-9a-fA-F]{40}$")
    if not sha_re.match(base_sha) or not sha_re.match(head_sha):
        raise ValueError("pull_request.base.sha or pull_request.head.sha missing or invalid")
    for sha in (base_sha, head_sha):
        _run_git(["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], repo_root)
    merge_base = _run_git(["merge-base", base_sha, head_sha], repo_root).decode("utf-8").strip()
    if not sha_re.match(merge_base):
        raise ValueError(f"Invalid merge-base: {merge_base!r}")
    raw = _run_git(["diff", "--name-status", "-M", "-z", merge_base, head_sha], repo_root)
    return parse_name_status_z(raw)


def select_outputs(files: list[str] | None) -> dict[str, bool]:
    """Compute output flags for `files` (`None` means fail-safe: run all PR-eligible outputs)."""
    if files is None:
        return {k: True for k in ALL_OUTPUTS}
    selected: set[str] = set()
    for path in files:
        area, needs = classify_path(path)
        print(f"  {area:<15} {json.dumps(path)}")
        selected.update(needs)
    return {k: (k in selected) for k in ALL_OUTPUTS}


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for GitHub Actions and local testing."""
    parser = argparse.ArgumentParser(description="Classify changed paths for CI.")
    parser.add_argument("--files", nargs="*", help="Explicit list of repository-relative paths.")
    parser.add_argument("--event-path", type=Path, help="Path to GitHub event JSON payload.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Git repository root.")
    args = parser.parse_args(argv)

    files: list[str] | None
    if args.files is not None:
        files = list(args.files)
    else:
        event_name = "pull_request" if args.event_path else os.environ.get("GITHUB_EVENT_NAME", "")
        if event_name != "pull_request":
            print(f"Event {event_name!r}: running full PR-eligible CI set.")
            files = None
        else:
            ev_path = args.event_path or Path(os.environ.get("GITHUB_EVENT_PATH", ""))
            try:
                if not ev_path.is_file():
                    raise FileNotFoundError(f"Event payload not found: {ev_path}")
                files = changed_files_from_event(ev_path, args.repo_root.resolve())
                print(f"Resolved {len(files)} changed path(s).")
            except Exception as exc:
                print(f"::warning::Could not resolve changed files ({exc}): running full PR-eligible CI set.")
                files = None

    result = select_outputs(files)
    lines = [f"{k}={'true' if v else 'false'}" for k, v in result.items()]
    for line in lines:
        print(line)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with Path(gh_out).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
