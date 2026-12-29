"""Tests for .github/scripts/ci-changes.py and GitHub-hosted workflow invariants."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "ci-changes.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
DEMOS_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "demos.yml"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("ci_changes", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CI_CHANGES = _load_module()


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
