"""Tests for .github/scripts/ci-changes.py and GitHub-hosted workflow invariants."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from coverage import CoverageData

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "ci-changes.py"
SPLIT_SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "split-core-tests.py"
HALVES_SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "check-coverage-halves.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
DEMOS_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "demos.yml"


def _load_module(name: str = "ci_changes", path: Path = SCRIPT_PATH) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CI_CHANGES = _load_module()
SPLIT_CORE_TESTS = _load_module("split_core_tests", SPLIT_SCRIPT_PATH)


@pytest.mark.parametrize(
    ("path", "expected_true"),
    [
        ("README.md", set()),
        ("docs/plan.md", {"site"}),
        ("docs/project-format.md", {"core", "site"}),
        ("core/tests/test_jobs.py", {"core"}),
        ("core/src/komadirector/jobs.py", set(CI_CHANGES.CODE_OUTPUTS)),
        ("core/uv.lock", set(CI_CHANGES.ALL_OUTPUTS)),
        ("app/ui/test/unit/timeline-export.test.ts", {"app"}),
        ("app/ui/src/App.tsx", {"app", "docs", "ui"}),
        ("app/shell-electron/test/quit.test.ts", {"app"}),
        (".github/workflows/ci.yml", set(CI_CHANGES.ALL_OUTPUTS)),
        (".github/scripts/check-private-values.py", set(CI_CHANGES.ALL_OUTPUTS)),
        (".github/private-values/allowlist.toml", set(CI_CHANGES.ALL_OUTPUTS)),
        ("core/tests/test_private_values.py", {"core"}),
    ],
)
def test_classify_path_rules(path: str, expected_true: set[str]) -> None:
    """Path rules enable only the PR-eligible outputs that can read the changed path."""
    result = CI_CHANGES.select_outputs([path])
    actual_true = {k for k, v in result.items() if v}
    assert actual_true == expected_true


def test_parse_name_status_z_handles_renames_and_non_ascii() -> None:
    """NUL-delimited git diff output handles renames and UTF-8 paths."""
    raw = b"M\x00docs/plan.md\x00R100\x00docs/old.md\x00docs/caf\xc3\xa9.md\x00"
    assert CI_CHANGES.parse_name_status_z(raw) == ["docs/plan.md", "docs/old.md", "docs/café.md"]


def test_select_outputs_fail_safe_on_none() -> None:
    """None (non-PR or detection error) enables every PR-eligible output."""
    assert all(CI_CHANGES.select_outputs(None).values())


def test_select_outputs_escapes_embedded_newlines(capsys: pytest.CaptureFixture[str]) -> None:
    """Logged paths are JSON-escaped so embedded newlines cannot forge runner commands."""
    CI_CHANGES.select_outputs(["docs/a\n::error::forged.md"])
    out = capsys.readouterr().out
    assert "\n::error::" not in out
    assert '"docs/a\\n::error::forged.md"' in out


def test_workflows_security_and_structure() -> None:
    """All workflows enforce hosted runners, contents: read, SHA pinning, and no credential persistence."""
    uses_re = re.compile(r"^\s*-?\s*uses:\s*(\S+)", re.MULTILINE)
    sha_re = re.compile(r"^[^@]+@[0-9a-f]{40}$")

    for wf in (CI_WORKFLOW, RELEASE_WORKFLOW, DEMOS_WORKFLOW):
        text = wf.read_text(encoding="utf-8")
        non_comment = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        assert "permissions:\n  contents: read\n" in text
        assert "pull_request_target" not in non_comment
        assert "self-hosted" not in non_comment
        uses = uses_re.findall(text)
        assert uses, f"expected action uses in {wf.name}"
        for ref in uses:
            assert sha_re.match(ref), f"Action not pinned to a 40-char SHA in {wf.name}: {ref}"
        # Verify every checkout block explicitly sets persist-credentials: false
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if "actions/checkout@" in line and not line.lstrip().startswith("#"):
                block = "\n".join(lines[idx : idx + 6])
                assert "persist-credentials: false" in block, (
                    f"checkout at {wf.name}:{idx + 1} missing persist-credentials: false"
                )

    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    ci_non_comment = "\n".join(line for line in ci_text.splitlines() if not line.lstrip().startswith("#"))
    assert "cancel-in-progress: true" in ci_text
    # Every job triggered by schedule must guard against private repositories
    for m in re.finditer(r"^    if:\s*(.+)$", ci_non_comment, re.MULTILINE):
        cond = m.group(1)
        if "schedule" in cond:
            assert "github.event.repository.private == false" in cond, (
                f"schedule job missing private guard: {cond}"
            )
    assert "uv sync --locked" in ci_text
    assert "\n  uv-lock:\n" in ci_text
    jobs = dict(re.findall(r"^  ([\w-]+):\n((?:    .*\n|\n)+)", ci_non_comment + "\n", re.MULTILINE))
    for removed in ("pytest -n ", "--dist ", "--ignore="):  # one process, and no test file left out
        assert removed not in ci_non_comment
    for system in ("linux", "windows"):
        halves, combined = jobs[f"core-{system}"], jobs[f"core-{system}-coverage"]
        assert "        shard: [1, 2]\n" in halves
        assert "split-core-tests.py --shard ${{ matrix.shard }} --total 2" in halves
        assert f"name: core-coverage-{system}-${{{{ matrix.shard }}}}" in halves
        # The two halves run the steps that are needed once in only one of them.
        for once in ("uv run ruff check", "run: uv run mypy", "Example plugins (type check and tests)"):
            step = next(part for part in halves.split("      - name: ") if once in part)
            assert "if: matrix.shard == 2" in step
        # The floor and the approval coverage count for both halves together, and only when both passed.
        assert f"needs: [changes, core-{system}]" in combined
        assert f"needs.core-{system}.result != 'success'" in combined
        both = f"coverage-{system}-1 coverage-{system}-2"
        order = (
            f"name: core-coverage-{system}-1",
            f"name: core-coverage-{system}-2",
            f"check-coverage-halves.py {both}",
            f"uv run coverage combine {both}",
            "uv run coverage report\n",
            "tools/check_approval_coverage.py",
        )
        places = [combined.index(part) for part in order]
        assert places == sorted(places)
    # All tests in one job: on macOS only, which a pull request never starts.
    assert "runs-on: macos-latest" in jobs["core"]
    assert "pull_request" not in jobs["core"]
    assert "tools/check_approval_coverage.py" in jobs["core"]
    assert ci_non_comment.count("./packaging/build-bundle.ps1") == 1
    assert ci_non_comment.count("tools/bench_bundle.py") == 1
    assert "KOMADIRECTOR_BROWSERS: chromium" in ci_text
    assert "KOMADIRECTOR_BROWSERS: chromium,webkit" in ci_text
    assert "--compositing=cpu" in ci_text
    assert "secrets." not in ci_non_comment
    opts = ("uv_lock:", "core:", "app:", "docs:", "electron:", "webkit:", "macos:", "installer:", "audit:")
    for opt in opts:
        assert f"      {opt}" in ci_text

    rel_text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    assert "reject-invalid-signed:" in rel_text
    assert "github.ref != 'refs/heads/main'" in rel_text
    assert "environment: release" in rel_text
    assert "github.ref == 'refs/heads/main'" in rel_text
    assert "macos-" not in rel_text


def test_changed_files_from_event_uses_immutable_shas(tmp_path: Path) -> None:
    """ci-changes.py diffs base..head from event payload even after HEAD moves."""

    def git(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True)
        return proc.stdout.strip()

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (tmp_path / "README.md").write_text("# Repo\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "docs")
    head_sha = git("rev-parse", "HEAD")

    (tmp_path / "README.md").write_text("# Repo updated\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "later")

    ev = tmp_path / "event.json"
    ev.write_text(
        json.dumps({"pull_request": {"base": {"sha": base_sha}, "head": {"sha": head_sha}}}), encoding="utf-8"
    )
    files = CI_CHANGES.changed_files_from_event(ev, tmp_path)
    assert files == ["docs/guide.md"]


def test_ci_changes_script_end_to_end_with_github_output(tmp_path: Path) -> None:
    """End-to-end subprocess check: non-ASCII rename, moved HEAD, GITHUB_OUTPUT, and malformed event."""
    import os
    import sys

    def git(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True)
        return proc.stdout.strip()

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "old.md").write_text("# Old\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")

    (tmp_path / "docs" / "old.md").rename(tmp_path / "docs" / "café.md")
    git("add", "-A")
    git("commit", "-m", "rename non-ascii")
    head_sha = git("rev-parse", "HEAD")

    # Move HEAD further to prove immutable event SHAs are used.
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "extra.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "moved head")

    ev = tmp_path / "event.json"
    ev.write_text(
        json.dumps({"pull_request": {"base": {"sha": base_sha}, "head": {"sha": head_sha}}}),
        encoding="utf-8",
    )
    out_file = tmp_path / "github_output.txt"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(ev),
        "GITHUB_OUTPUT": str(out_file),
    }
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = dict(
        line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines() if "=" in line
    )
    assert parsed["site"] == "true"
    assert parsed["core"] == "false"
    assert parsed["app"] == "false"
    assert "docs/old.md" in proc.stdout

    # Malformed event JSON fails safe and enables all PR-eligible outputs.
    bad_ev = tmp_path / "bad.json"
    bad_ev.write_text("{not valid json", encoding="utf-8")
    bad_out = tmp_path / "bad_output.txt"
    env_bad = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(bad_ev),
        "GITHUB_OUTPUT": str(bad_out),
    }
    subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=tmp_path,
        env=env_bad,
        capture_output=True,
        text=True,
        check=True,
    )
    bad_parsed = dict(
        line.split("=", 1) for line in bad_out.read_text(encoding="utf-8").splitlines() if "=" in line
    )
    assert all(bad_parsed[k] == "true" for k in CI_CHANGES.ALL_OUTPUTS)


def test_split_core_tests_partitions_all_repo_files_without_gaps_or_duplicates() -> None:
    """The real repo's core and plugin test files split into two disjoint, complete shards."""
    core_dir = REPO_ROOT / "core"
    all_files = SPLIT_CORE_TESTS.discover_test_files(core_dir)
    assert "tests/test_workflow_queue.py" in all_files
    assert "tests/test_ci_changes.py" in all_files
    assert "../plugins/waifu2x/tests/test_waifu2x.py" in all_files
    assert "../plugins/fake/tests/test_fakes.py" in all_files

    shards = SPLIT_CORE_TESTS.split_test_files(all_files, 2, core_dir=core_dir)
    assert len(shards) == 2
    assert shards[0] and shards[1]
    assert set(shards[0]).isdisjoint(shards[1])
    combined = shards[0] + shards[1]
    assert len(combined) == len(set(combined)) == len(all_files)
    assert sorted(combined) == all_files
    assert set(SPLIT_CORE_TESTS.SLOW_FILE_SECONDS) <= set(all_files), "a slow file was renamed or removed"
    for rel in combined:
        assert (core_dir / rel).is_file(), f"emitted path does not exist: {rel}"


def test_split_core_tests_covers_what_pytest_collects() -> None:
    """The two halves hold exactly the files a plain `pytest` run (the macOS job) finds tests in."""
    core_dir = REPO_ROOT / "core"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", "", "-p", "no:cacheprovider"],
        cwd=core_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stdout[-2000:]
    # Pytest shows files outside core/ by name only; it refuses two test files of the same name.
    collected = {line.split("::")[0].split("/")[-1] for line in proc.stdout.splitlines() if "::" in line}
    files = SPLIT_CORE_TESTS.discover_test_files(core_dir)
    halves = SPLIT_CORE_TESTS.split_test_files(files, 2, core_dir=core_dir)
    names = [rel.split("/")[-1] for half in halves for rel in half]
    assert sorted(names) == sorted(collected)


def test_split_core_tests_includes_new_files_and_rejects_bad_shards(tmp_path: Path) -> None:
    """New test files in core or plugin testpaths are assigned once; bad shards fail."""
    core_dir = tmp_path / "core"
    (core_dir / "tests" / "nested").mkdir(parents=True)
    (core_dir / "tests" / "__pycache__").mkdir(parents=True)
    (tmp_path / "plugins" / "demo" / "tests").mkdir(parents=True)
    (core_dir / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests", "../plugins/demo/tests"]\n',
        encoding="utf-8",
    )

    # Initial test files plus non-test helpers and pycache files that must be ignored.
    (core_dir / "tests" / "test_alpha.py").write_text("x = 1\n" * 50, encoding="utf-8")
    (core_dir / "tests" / "nested" / "beta_test.py").write_text("x = 2\n" * 20, encoding="utf-8")
    (core_dir / "tests" / "helper.py").write_text("helper = True\n", encoding="utf-8")
    (core_dir / "tests" / "__pycache__" / "test_cached.py").write_text("", encoding="utf-8")
    (tmp_path / "plugins" / "demo" / "tests" / "test_demo.py").write_text("x = 3\n" * 30, encoding="utf-8")

    # Add brand-new test files and verify they appear in exactly one shard without modifying the script.
    (core_dir / "tests" / "test_brand_new.py").write_text("x = 4\n" * 40, encoding="utf-8")
    new_plugin_test = tmp_path / "plugins" / "demo" / "tests" / "new_plugin_test.py"
    new_plugin_test.write_text("x = 5\n" * 10, encoding="utf-8")

    expected = sorted(
        [
            "tests/test_alpha.py",
            "tests/nested/beta_test.py",
            "tests/test_brand_new.py",
            "../plugins/demo/tests/test_demo.py",
            "../plugins/demo/tests/new_plugin_test.py",
        ]
    )

    discovered = SPLIT_CORE_TESTS.discover_test_files(core_dir)
    assert discovered == expected

    # Verify CLI output across both shards covers every file exactly once.
    cli_shards: list[list[str]] = []
    for shard in (1, 2):
        proc = subprocess.run(
            [
                sys.executable,
                str(SPLIT_SCRIPT_PATH),
                "--shard",
                str(shard),
                "--total",
                "2",
                "--core-dir",
                str(core_dir),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cli_shards.append([line for line in proc.stdout.splitlines() if line.strip()])

    assert set(cli_shards[0]).isdisjoint(cli_shards[1])
    assert sorted(cli_shards[0] + cli_shards[1]) == expected

    # Out-of-range shard fails non-zero.
    bad = subprocess.run(
        [sys.executable, str(SPLIT_SCRIPT_PATH), "--shard", "3", "--total", "2", "--core-dir", str(core_dir)],
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0

    # A testpaths folder that is gone fails instead of silently dropping its tests.
    (new_plugin_test.parent / "test_demo.py").unlink()
    new_plugin_test.unlink()
    new_plugin_test.parent.rmdir()
    with pytest.raises(FileNotFoundError):
        SPLIT_CORE_TESTS.discover_test_files(core_dir)


def _coverage_half(path: Path, arcs: set[tuple[int, int]]) -> None:
    """Write a valid raw coverage file with branch data that measured one file."""
    data = CoverageData(basename=str(path))
    data.add_arcs({"src/example.py": arcs})
    data.write()
    data.close()


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (None, ""),
        ("missing", "the file is missing"),
        ("empty", "the file is empty"),
        ("corrupt", "it cannot be read"),
        ("zero-hit", "it has no recorded arc"),
        ("line-only", "it has no branch data"),
    ],
)
@pytest.mark.parametrize("half", [1, 2])
def test_coverage_halves_must_both_hold_branch_data(
    tmp_path: Path, half: int, bad: str | None, reason: str
) -> None:
    """Two good halves pass; one that is missing, empty, corrupt or without hits fails and is named."""
    paths = [tmp_path / f"coverage-windows-{n}" for n in (1, 2)]
    for path in paths:
        _coverage_half(path, {(-1, 1), (1, -1)})
    target = paths[half - 1]
    if bad is not None:
        target.unlink()
    if bad == "empty":
        target.touch()
    elif bad == "corrupt":
        target.write_bytes(b"not a db")
    elif bad == "zero-hit":
        _coverage_half(target, set())
    elif bad == "line-only":
        lines = CoverageData(basename=str(target))
        lines.add_lines({"src/example.py": {1}})
        lines.write()
        lines.close()

    proc = subprocess.run(
        [sys.executable, str(HALVES_SCRIPT_PATH), *map(str, paths)], capture_output=True, text=True
    )
    if bad is None:
        assert proc.returncode == 0, proc.stderr
    else:
        assert proc.returncode == 1
        assert f"{target.name} cannot be used: {reason}" in proc.stderr
        assert proc.stderr.count("cannot be used") == 1
