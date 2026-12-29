"""Tests for symbol-level doc-comment checking, audit batches, and MkDocs hooks."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from direct_python import PYTHON

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_CHECK_SCRIPT = _load_module(
    "komadirector_test_check_doc_comments",
    REPO_ROOT / ".github" / "scripts" / "check-doc-comments.py",
)
_DOCS_HOOKS = _load_module(
    "komadirector_test_docs_hooks",
    REPO_ROOT / "docs" / "hooks.py",
)
_AUDIT_SCRIPT = _load_module(
    "komadirector_test_audit",
    REPO_ROOT / ".github" / "scripts" / "audit.py",
)


def _setup_mini_core(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "pyproject.toml").write_text(
        (REPO_ROOT / "core" / "pyproject.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return proc.stdout.decode("utf-8").strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")


def test_filter_doc_lint_targets_selects_only_src_files(tmp_path: Path) -> None:
    """Only existing Python/TypeScript source files (excluding generated/tests) are selected."""
    files = [
        "core/src/komadirector/sample.py",
        "core/tests/test_sample.py",
        "plugins/fake/src/komadirector_fake/sample.py",
        "plugins/fake/tests/test_fake.py",
        "app/core-client/src/client.ts",
        "app/core-client/src/generated/core-api.ts",
        "app/shell-contract/src/testing/helper.ts",
        "app/shell-contract/testing/suite.ts",
        "app/ui/src/frame/TopBar.tsx",
        "app/ui/test/unit/sample.test.ts",
        "docs/logging.md",
    ]
    for rel in files:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    py_files, ts_files = _CHECK_SCRIPT.filter_doc_lint_targets(
        [*files, "core/src/komadirector/deleted.py"],
        repo_root=tmp_path,
    )
    assert py_files == [
        "core/src/komadirector/sample.py",
        "plugins/fake/src/komadirector_fake/sample.py",
    ]
    assert ts_files == [
        "core-client/src/client.ts",
        "shell-contract/src/testing/helper.ts",
        "ui/src/frame/TopBar.tsx",
    ]


def test_b1_python_flags_only_changed_public_symbols_and_ignores_private_docstrings(tmp_path: Path) -> None:
    """Untouched undocumented neighbors and old private docstrings never fail a PR."""
    _setup_mini_core(tmp_path)
    base = (
        "def _private_old(x: int) -> int:\n"
        '    """Bad multiline summary\n'
        '    without blank line."""\n'
        "    return x\n\n"
        "def untouched_neighbor() -> int:\n"
        "    return 1\n\n"
        "class LegacyBox:\n"
        "    def untouched_method(self) -> int:\n"
        "        return 2\n\n"
        "    def edited_method(self) -> int:\n"
        "        return 3\n"
    )
    # Editing only edited_method with a valid docstring must pass cleanly.
    head_good = (
        "def _private_old(x: int) -> int:\n"
        '    """Bad multiline summary\n'
        '    without blank line."""\n'
        "    return x\n\n"
        "def untouched_neighbor() -> int:\n"
        "    return 1\n\n"
        "class LegacyBox:\n"
        "    def untouched_method(self) -> int:\n"
        "        return 2\n\n"
        "    def edited_method(self) -> int:\n"
        '        """Return updated value."""\n'
        "        return 4\n"
    )
    assert (
        _CHECK_SCRIPT.check_python_file_docs(
            "core/src/komadirector/sample.py",
            base,
            head_good,
            repo_root=tmp_path,
            python_exe=PYTHON,
        )
        == []
    )

    # Editing edited_method body without a docstring flags ONLY LegacyBox.edited_method.
    head_bad = base.replace("return 3", "return 4")
    violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/sample.py",
        base,
        head_bad,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    assert [(v.symbol, v.code) for v in violations] == [("LegacyBox.edited_method", "D102")]


def test_changed_getter_is_checked_even_with_unchanged_setter(tmp_path: Path) -> None:
    _setup_mini_core(tmp_path)
    base = """class Box:
    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, new):
        self._value = new
"""
    head = base.replace("return self._value", "return self._value + 1")
    violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/sample.py", base, head, repo_root=tmp_path
    )
    assert [(v.symbol, v.code, v.line) for v in violations] == [("Box.value", "D102", 3)]


@pytest.mark.parametrize("status, output", [(1, b""), (0, b""), (1, b"[]"), (1, b"not JSON")])
def test_ts_checker_rejects_missing_or_invalid_report(
    monkeypatch: pytest.MonkeyPatch, status: int, output: bytes
) -> None:
    monkeypatch.setattr(_CHECK_SCRIPT.shutil, "which", lambda _: "node")
    result = subprocess.CompletedProcess(["node"], status, output, b"checker failed")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)
    with pytest.raises(RuntimeError, match="checker failed"):
        _CHECK_SCRIPT.run_ts_doc_checks(
            [{"filePath": "ui/src/sample.ts", "baseSource": None, "headSource": "export const x = 1;"}]
        )


def test_b2_python_noqa_cannot_bypass_doc_comment_check(tmp_path: Path) -> None:
    """Inline `# noqa: D...` and file-level `# ruff: noqa` are rejected and do not silence D rules."""
    _setup_mini_core(tmp_path)
    src = '"""Sample module."""\n\ndef sneaky(x: int) -> int:  # noqa: D103\n    return x + 1\n'
    violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/sneaky.py",
        None,
        src,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    codes = {v.code for v in violations}
    assert "D103" in codes
    assert "no-noqa-d" in codes

    file_noqa = (
        '# ruff: noqa: D\n"""Sample module."""\n\ndef ok() -> int:\n    """Return one."""\n    return 1\n'
    )
    file_violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/file_noqa.py",
        None,
        file_noqa,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    assert any(v.code == "no-noqa-d" for v in file_violations)


def test_python_newly_added_noqa_on_ast_unchanged_declaration_fails(tmp_path: Path) -> None:
    """Adding a blanket `# noqa` or `# noqa: D...` to an AST-unchanged public def is rejected."""
    _setup_mini_core(tmp_path)
    base = '"""Sample module."""\n\ndef legacy(x: int) -> int:\n    return x + 1\n'

    for suffix in ("# noqa", "# noqa: D103", "# noqa: E501, D103"):
        head = f'"""Sample module."""\n\ndef legacy(x: int) -> int:  {suffix}\n    return x + 1\n'
        violations = _CHECK_SCRIPT.check_python_file_docs(
            "core/src/komadirector/legacy.py",
            base,
            head,
            repo_root=tmp_path,
            python_exe=PYTHON,
        )
        codes = {v.code for v in violations}
        assert "no-noqa-d" in codes, f"expected no-noqa-d for {suffix!r}"
        assert "D103" in codes, f"expected D103 for {suffix!r}"

    # Unrelated non-D suppression on an untouched public function must not trigger doc-lint failure.
    head_other = '"""Sample module."""\n\ndef legacy(x: int) -> int:  # noqa: E501\n    return x + 1\n'
    assert (
        _CHECK_SCRIPT.check_python_file_docs(
            "core/src/komadirector/legacy.py",
            base,
            head_other,
            repo_root=tmp_path,
            python_exe=PYTHON,
        )
        == []
    )


@pytest.mark.parametrize("directive", ["# noqa: D103", "# noqa"])
def test_python_new_private_noqa_does_not_blame_untouched_public_twin(tmp_path: Path, directive: str) -> None:
    """An identical directive added to a private def must not make an untouched public twin fail."""
    _setup_mini_core(tmp_path)
    base = (
        '"""Sample module."""\n\n'
        "def _internal() -> int:\n    return 1\n\n\n"
        f"def legacy() -> int:  {directive}\n    return 2\n"
    )
    head = (
        '"""Sample module."""\n\n'
        f"def _internal() -> int:  {directive}\n    return 1\n\n\n"
        f"def legacy() -> int:  {directive}\n    return 2\n"
    )
    violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/twin.py",
        base,
        head,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    assert violations == []


@pytest.mark.parametrize("directive", ["# noqa: D103", "# noqa"])
def test_python_new_public_noqa_is_flagged_despite_private_twin(tmp_path: Path, directive: str) -> None:
    """A directive added to a public def is flagged even if a later private def already has it."""
    _setup_mini_core(tmp_path)
    base = (
        '"""Sample module."""\n\n'
        "def legacy() -> int:\n    return 1\n\n\n"
        f"def _internal() -> int:  {directive}\n    return 2\n"
    )
    head = (
        '"""Sample module."""\n\n'
        f"def legacy() -> int:  {directive}\n    return 1\n\n\n"
        f"def _internal() -> int:  {directive}\n    return 2\n"
    )
    violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/twin.py",
        base,
        head,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    found = {(v.code, v.line, v.symbol) for v in violations}
    assert ("no-noqa-d", 3, "legacy") in found
    assert ("D103", 3, "legacy") in found
    assert all(v.symbol == "legacy" for v in violations)


def test_python_discovers_public_defs_under_control_flow(tmp_path: Path) -> None:
    """Public defs under if/TYPE_CHECKING/try blocks and dual branches are discovered and checked."""
    _setup_mini_core(tmp_path)
    src = (
        '"""Sample module."""\n\n'
        "from typing import TYPE_CHECKING\n\n"
        "if True:\n"
        "    def under_if() -> int:\n"
        "        return 1\n\n"
        "if TYPE_CHECKING:\n"
        "    def under_tc() -> int:\n"
        "        return 2\n\n"
        "try:\n"
        "    def under_try() -> int:\n"
        "        return 3\n"
        "except RuntimeError:\n"
        "    def under_except() -> int:\n"
        "        return 4\n"
    )
    violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/cf.py",
        None,
        src,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    flagged = {(v.symbol, v.code) for v in violations}
    assert ("under_if", "D103") in flagged
    assert ("under_tc", "D103") in flagged
    assert ("under_try", "D103") in flagged
    assert ("under_except", "D103") in flagged

    # Dual if/else branches with the same function name must not overwrite each other.
    dual_base = (
        '"""Sample module."""\n\n'
        "if True:\n"
        "    def platform_fn() -> int:\n"
        "        return 1\n"
        "else:\n"
        "    def platform_fn() -> int:\n"
        '        """Fallback branch."""\n'
        "        return 2\n"
    )
    dual_head = dual_base.replace("return 1", "return 10")
    dual_violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/dual.py",
        dual_base,
        dual_head,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    assert [(v.symbol, v.code) for v in dual_violations] == [("platform_fn", "D103")]


def test_b4_and_s1_git_diff_handles_non_ascii_renames_deletes_and_root_commits(tmp_path: Path) -> None:
    """NUL-delimited rename-aware diff keeps non-ASCII paths, handles renames/deletes and root commits."""
    _init_git_repo(tmp_path)
    _setup_mini_core(tmp_path)

    # Root commit with an undocumented legacy file and a file to delete later.
    old_file = tmp_path / "core" / "src" / "komadirector" / "legacy.py"
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text('"""Legacy."""\n\ndef keep() -> int:\n    return 1\n', encoding="utf-8")
    to_delete = tmp_path / "core" / "src" / "komadirector" / "drop.py"
    to_delete.write_text('"""Drop."""\n\ndef gone() -> int:\n    return 0\n', encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "root")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")

    # Root commit mode (no origin/main, no main, no parent) uses EMPTY_TREE_SHA.
    eff_root, root_entries = _CHECK_SCRIPT.get_git_changed_files(
        "empty", head_ref=base_sha, repo_root=tmp_path
    )
    assert eff_root == _CHECK_SCRIPT.EMPTY_TREE_SHA
    assert {e.new_path for e in root_entries} >= {
        "core/src/komadirector/legacy.py",
        "core/src/komadirector/drop.py",
    }

    # Commit 2: rename legacy.py -> renamed.py (unchanged), delete drop.py, add non-ASCII café.py.
    renamed = tmp_path / "core" / "src" / "komadirector" / "renamed.py"
    old_file.rename(renamed)
    to_delete.unlink()
    non_ascii = tmp_path / "core" / "src" / "komadirector" / "café.py"
    non_ascii.write_text('"""Unicode path test."""\n\ndef added() -> int:\n    return 2\n', encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "rename delete and non-ascii")
    head_sha = _git(tmp_path, "rev-parse", "HEAD")

    eff_base, entries = _CHECK_SCRIPT.get_git_changed_files(base_sha, head_ref=head_sha, repo_root=tmp_path)
    assert eff_base == base_sha
    by_new = {e.new_path: e for e in entries}
    assert "core/src/komadirector/drop.py" not in by_new
    assert by_new["core/src/komadirector/renamed.py"].status == "R"
    assert by_new["core/src/komadirector/renamed.py"].old_path == "core/src/komadirector/legacy.py"
    assert by_new["core/src/komadirector/café.py"].status == "A"

    # Pure rename of legacy.py must not flag untouched `keep()`.
    renamed_base = _CHECK_SCRIPT.read_git_blob(
        eff_base, "core/src/komadirector/legacy.py", repo_root=tmp_path
    )
    renamed_head = _CHECK_SCRIPT.read_git_blob(
        head_sha, "core/src/komadirector/renamed.py", repo_root=tmp_path
    )
    assert (
        _CHECK_SCRIPT.check_python_file_docs(
            "core/src/komadirector/renamed.py",
            renamed_base,
            renamed_head,
            repo_root=tmp_path,
            python_exe=PYTHON,
        )
        == []
    )

    # Newly added non-ASCII file flags `added()`.
    unicode_head = _CHECK_SCRIPT.read_git_blob(head_sha, "core/src/komadirector/café.py", repo_root=tmp_path)
    ko_violations = _CHECK_SCRIPT.check_python_file_docs(
        "core/src/komadirector/café.py",
        None,
        unicode_head,
        repo_root=tmp_path,
        python_exe=PYTHON,
    )
    assert any(v.symbol == "added" and v.code == "D103" for v in ko_violations)

    # Missing origin/main and main on a non-root repo fails loudly rather than silently passing.
    _git(tmp_path, "checkout", "-b", "feature-only")
    _git(tmp_path, "branch", "-D", "master") if _CHECK_SCRIPT._git_ref_exists("master", tmp_path) else None
    if _CHECK_SCRIPT._git_ref_exists("main", tmp_path):
        _git(tmp_path, "branch", "-D", "main")
    with pytest.raises(RuntimeError, match="Neither 'origin/main' nor 'main'"):
        _CHECK_SCRIPT.resolve_git_diff_range(None, None, repo_root=tmp_path)


def test_b4_fails_on_incomplete_diff_or_missing_event_shas(tmp_path: Path) -> None:
    """Truncated git diff streams or missing PR event SHAs fail loudly."""
    with pytest.raises(RuntimeError, match="Truncated"):
        _CHECK_SCRIPT.parse_name_status_z(b"R100\0only_old_path\0")
    with pytest.raises(RuntimeError, match="Unsupported"):
        _CHECK_SCRIPT.parse_name_status_z(b"Z\0foo.py\0")

    bad_event = tmp_path / "event.json"
    bad_event.write_text(json.dumps({"pull_request": {"base": {}}}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing"):
        _CHECK_SCRIPT.resolve_pr_event_shas(bad_event)


def test_b6_audit_python_pin_batches_cover_all_distinct_versions() -> None:
    """Audit batches include every distinct (name, version) pair across uv.lock and docs/requirements.txt."""
    batches = _AUDIT_SCRIPT.python_pin_batches()
    assert len(batches) >= 2
    for batch in batches:
        names = [_AUDIT_SCRIPT.normalize(spec.split("==")[0]) for spec in batch]
        assert len(names) == len(set(names)), "each pip-audit batch must have unique package names"
    all_specs = {spec.lower() for batch in batches for spec in batch}
    assert "idna==3.21" in all_specs
    assert "idna==3.22" in all_specs


def test_audit_handles_pip_audit_skipped_rows_and_reports_coverage_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipped pip-audit rows without version/vulns do not crash and appear in the audit summary."""
    monkeypatch.setattr(_AUDIT_SCRIPT, "osv_severity", lambda ids: "high")
    protocol_report = {
        "dependencies": [
            {
                "name": "Internal_Only_Pkg",
                "skip_reason": "Dependency not found on PyPI and could not be audited: 404",
            },
            {
                "name": "clean-pkg",
                "version": "1.2.3",
                "vulns": [],
            },
            {
                "name": "vuln-pkg",
                "version": "2.0.0",
                "vulns": [
                    {
                        "id": "GHSA-test-0001-0002",
                        "aliases": ["CVE-2099-0001"],
                        "description": "Sample vulnerability\nmore details",
                    }
                ],
            },
        ],
        "fixes": [],
    }

    advisories, skipped = _AUDIT_SCRIPT.parse_pip_audit_report(protocol_report)
    assert len(advisories) == 1
    assert advisories[0].package == "vuln-pkg"
    assert advisories[0].version == "2.0.0"
    assert advisories[0].id == "GHSA-test-0001-0002"
    assert len(skipped) == 1
    assert skipped[0].package == "internal-only-pkg"
    assert "404" in skipped[0].reason

    summary = _AUDIT_SCRIPT.format_audit_summary(advisories, [], [], skipped)
    assert "Audit coverage gaps (skipped packages)" in summary
    assert "internal-only-pkg" in summary
    assert "Dependency not found on PyPI" in summary
    assert "vuln-pkg 2.0.0" in summary


def test_rewrite_repo_links_rewrites_existing_and_preserves_broken(tmp_path: Path) -> None:
    """Existing repo links outside docs/ become GitHub URLs; broken links stay for --strict."""
    (tmp_path / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (tmp_path / "docs" / "wireframes").mkdir(parents=True)
    (tmp_path / "docs" / "plan.md").write_text("# Plan\n", encoding="utf-8")
    md = (
        "See [`LICENSE`](../LICENSE), [wireframes](wireframes/), [plan](plan.md), "
        "inline `[skip](../LICENSE)` and [missing](../NO_SUCH_FILE.md).\n"
    )
    out = _DOCS_HOOKS.rewrite_repo_links(
        md,
        "status.md",
        "https://github.com/example/project",
        repo_root=tmp_path,
    )
    assert "[`LICENSE`](https://github.com/example/project/blob/main/LICENSE)" in out
    assert "[wireframes](https://github.com/example/project/tree/main/docs/wireframes)" in out
    assert "[plan](plan.md)" in out
    assert "`[skip](../LICENSE)`" in out
    assert "[missing](../NO_SUCH_FILE.md)" in out


def test_escape_typedoc_array_brackets() -> None:
    """Adjacent [][] outside code is escaped while fenced/inline code is preserved."""
    md = "`activeGaps`: `string`[][];\n```ts\nconst x: string[][] = [];\n```\n`inline[][]`\n"
    out = _DOCS_HOOKS.escape_typedoc_array_brackets(md)
    assert r"`activeGaps`: `string`\[\]\[\];" in out
    assert "const x: string[][] = [];" in out
    assert "`inline[][]`" in out


def test_s2_discover_python_modules_confines_to_repo_root(tmp_path: Path) -> None:
    """Discovery finds core and plugin modules inside the repo and refuses paths outside repo_root."""
    core_mods = _DOCS_HOOKS.discover_python_modules(
        REPO_ROOT / "core" / "src" / "komadirector",
        "komadirector",
    )
    assert "komadirector.logs" in core_mods
    assert "komadirector.project.model" in core_mods
    assert all(not part.startswith("_") for mod in core_mods for part in mod.split("."))

    plugins = {name for name, _, _ in _DOCS_HOOKS.discover_plugin_packages()}
    assert {"acp", "builtin", "comfyui", "fake", "gemini", "waifu2x", "webcodecs"} <= plugins

    outside = tmp_path / "outside"
    repo = tmp_path / "repo"
    outside.mkdir()
    repo.mkdir()
    (outside / "__init__.py").write_text("", encoding="utf-8")
    (outside / "secret.py").write_text("", encoding="utf-8")
    assert _DOCS_HOOKS.discover_python_modules(outside, "outside", repo_root=repo) == []


def test_rewrite_repo_links_validates_anchors_and_git_tracking(tmp_path: Path) -> None:
    """Rewritten GitHub links require git-tracked targets and valid heading/HTML/line anchors."""
    _init_git_repo(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "AGENTS.md").write_text(
        '# App\n\n## Tests\n\n```md\n## Not A Heading\n```\n\n## Tests\n\n<a id="custom-id"></a>\n',
        encoding="utf-8",
    )
    (tmp_path / "LICENSE").write_text("MIT\nLine 2\nLine 3\n", encoding="utf-8")
    _git(tmp_path, "add", "app/AGENTS.md", "LICENSE")
    _git(tmp_path, "commit", "-m", "track app agents and license")

    # Exists on disk, but untracked in git (must not become a /blob/main/ URL).
    (tmp_path / "LOCAL.md").write_text("# Local only\n", encoding="utf-8")

    md = "\n".join(
        [
            "[ok](../app/AGENTS.md#tests)",
            "[dup](../app/AGENTS.md#tests-1)",
            "[html](../app/AGENTS.md#custom-id)",
            "[line](../LICENSE#L1-L2)",
            "[bad-anchor](../app/AGENTS.md#no-such-section)",
            "[fenced](../app/AGENTS.md#not-a-heading)",
            "[bad-line](../LICENSE#L1-L99)",
            "[untracked](../LOCAL.md)",
            "[dir-anchor](../app#tests)",
        ]
    )
    out = _DOCS_HOOKS.rewrite_repo_links(
        md,
        "status.md",
        "https://github.com/example/project",
        repo_root=tmp_path,
    )
    assert "[ok](https://github.com/example/project/blob/main/app/AGENTS.md#tests)" in out
    assert "[dup](https://github.com/example/project/blob/main/app/AGENTS.md#tests-1)" in out
    assert "[html](https://github.com/example/project/blob/main/app/AGENTS.md#custom-id)" in out
    assert "[line](https://github.com/example/project/blob/main/LICENSE#L1-L2)" in out
    assert "[bad-anchor](../app/AGENTS.md#no-such-section)" in out
    assert "[fenced](../app/AGENTS.md#not-a-heading)" in out
    assert "[bad-line](../LICENSE#L1-L99)" in out
    assert "[untracked](../LOCAL.md)" in out
    assert "[dir-anchor](../app#tests)" in out


def test_docs_tree_and_file_collection_block_escaping_junction_or_symlink(tmp_path: Path) -> None:
    """Junctions or symlinks under docs/ pointing outside repo_root are blocked and filtered."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret\n", encoding="utf-8")

    repo = tmp_path / "repo"
    docs_dir = repo / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "index.md").write_text("# Home\n", encoding="utf-8")
    theme_dir = tmp_path / "theme"
    theme_dir.mkdir()
    (theme_dir / "style.css").write_text("body{}\n", encoding="utf-8")

    # Clean docs tree passes validation.
    _DOCS_HOOKS.validate_docs_tree(docs_dir, repo_root=repo)

    link_path = docs_dir / "escaped"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(outside)],
            check=True,
            capture_output=True,
        )
    else:
        link_path.symlink_to(outside, target_is_directory=True)

    try:
        with pytest.raises(ValueError, match="outside the repository boundary"):
            _DOCS_HOOKS.validate_docs_tree(docs_dir, repo_root=repo)

        in_repo_file = SimpleNamespace(
            src_uri="index.md",
            src_dir=str(docs_dir),
            abs_src_path=str(docs_dir / "index.md"),
        )
        escaped_file = SimpleNamespace(
            src_uri="escaped/secret.txt",
            src_dir=str(docs_dir),
            abs_src_path=str(link_path / "secret.txt"),
        )
        theme_file = SimpleNamespace(
            src_uri="assets/style.css",
            src_dir=str(theme_dir),
            abs_src_path=str(theme_dir / "style.css"),
        )
        virtual_file = SimpleNamespace(
            src_uri="api/core/index.md",
            src_dir=None,
            abs_src_path=None,
        )
        collection = [in_repo_file, escaped_file, theme_file, virtual_file]
        _DOCS_HOOKS.filter_files_within_repo(collection, docs_dir, repo_root=repo)
        assert collection == [in_repo_file, theme_file, virtual_file]
    finally:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "rmdir", str(link_path)], check=False, capture_output=True)
        elif link_path.is_symlink():
            link_path.unlink()
