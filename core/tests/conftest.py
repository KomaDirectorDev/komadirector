from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import lost_workers
import pytest
import stuck_tests

from komadirector import logs
from komadirector.settings import CONFIG_ENV


def pytest_configure(config: pytest.Config) -> None:
    """Print a test that hangs, and a failed one, before the run ends; fail a run that lost a worker."""
    stuck_tests.register(config)
    lost_workers.register(config)


@pytest.fixture(autouse=True)
def no_project_in_logs() -> Iterator[None]:
    """Clear the project name of the log lines: a test that ends with a project open leaves it set."""
    logs.set_project(None)
    yield
    logs.set_project(None)


def _forget_secrets() -> None:
    with logs._secrets_lock:
        if logs._secrets:
            logs._permanent = frozenset()
            logs._scoped.clear()
            logs._rebuild()


@pytest.fixture(autouse=True)
def no_secrets_in_logs() -> Iterator[None]:
    """Forget the values registered as secrets: a test that leaves one would have its text replaced in the
    log lines of every later test in the same process, whichever those are."""
    _forget_secrets()
    yield
    _forget_secrets()


@pytest.fixture(autouse=True)
def isolated_config_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Never touch the real user config folder in tests."""
    folder = tmp_path_factory.mktemp("config")
    monkeypatch.setenv(CONFIG_ENV, str(folder))
    return folder


HEADERLESS_LEGACY_MODULES = frozenset(
    f"test_{name}.py"
    for name in (
        "api",
        "assistant",
        "assistant_live",
        "assistant_queue",
        "connections",
        "evaluations",
        "full_flow",
        "gap_routing",
        "gaps",
        "job_api",
        "masks",
        "motion_clips",
        "operation_queue",
        "pages",
        "preprocess",
        "project_opening",
        "project_plugins",
        "project_session",
        "render_timeline_v2",
        "runners",
        "runs",
        "settings",
        "storyboard_import",
        "timeline_clips",
        "timeline_edit",
        "timeline_export",
        "timeline_time_model",
        "two_stage",
        "untitled",
        "workflow_editing",
        "workflow_queue",
    )
)
"""Modules written before strict W whose own clients still change the project without an opening.

Only these get the compatibility pin; every other module, and every new one, runs with the shipped
rule. Remove a module from this list once its tests name the opening.
"""


@pytest.fixture(autouse=True)
def headerless_changes(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a legacy module's own main-token client change the project without naming its opening.

    The app refuses such a change (428 `ProjectOpeningRequired`, `REQUIRE_OPENING`). Modules listed in
    `HEADERLESS_LEGACY_MODULES` drive the API directly and were written before that rule, so they run
    with the compatibility pin: a headerless change is pinned once to the opening open when it arrives.
    Every other module keeps the shipped rule, and so does a test marked `production_opening_rule`
    in a legacy module (`test_a_headerless_change_is_refused_by_default`).
    """
    legacy = request.node.path.name in HEADERLESS_LEGACY_MODULES
    if legacy and request.node.get_closest_marker("production_opening_rule") is None:
        from komadirector.api import state

        monkeypatch.setattr(state, "REQUIRE_OPENING", False)
