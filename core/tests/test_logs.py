"""Application logging: setup, files, handler failures, diagnostic mode and redaction."""

from __future__ import annotations

import json
import logging
import shutil
import sys
import threading
import time
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from komadirector import logs

# The shell's redaction tests read the same cases (app/shell-electron/test/unit/redact.test.ts).
CASES_FILE = Path(__file__).parent / "fixtures" / "redaction-cases.json"


@pytest.fixture(autouse=True)
def root_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Restores the root logger, the hooks `setup_logging` replaces, and diagnostic mode."""
    monkeypatch.delenv(logs.DIAGNOSTIC_ENV, raising=False)
    monkeypatch.delenv(logs.LOG_LEVEL_ENV, raising=False)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    hooks, thread_hook = sys.excepthook, threading.excepthook
    yield
    for handler in list(logs._installed):
        root.removeHandler(handler)
        handler.close()
    logs._installed.clear()
    root.handlers[:] = handlers
    root.setLevel(level)
    sys.excepthook, threading.excepthook = hooks, thread_hook
    logs._diagnostic = False
    logs._diagnostic_source = "default"


def setup(folder: Path, **kwargs: Any) -> Path:
    path = logs.setup_logging(folder=folder, stderr=False, **kwargs)
    assert path is not None
    return path


def text_of(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def diagnostic(on: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(logs.DIAGNOSTIC_ENV, "1" if on else "0")
    logs.apply_diagnostic_setting(None)


# ------------------------------------------------------------------------------------------ setup


def test_a_line_has_time_level_source_module_and_context(tmp_path: Path) -> None:
    path = setup(tmp_path)
    assert path.parent == tmp_path and path.name.startswith("core-") and path.suffix == ".log"
    logs.set_project("my-book")
    with logs.log_context(job="ab12"):
        logging.getLogger("komadirector.jobs").info("job started: %s", "fake.generate")
    stamp, level, source, rest = text_of(path).splitlines()[-1].split(None, 3)
    assert stamp[:4].isdigit() and "T" in stamp and stamp[23] in "+-"
    assert (level, source) == ("INFO", "core")
    assert rest == "komadirector.jobs [project=my-book job=ab12]: job started: fake.generate"


def test_level_comes_from_the_environment_then_the_setting_then_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(tmp_path)
    assert logging.getLogger().level == logging.INFO
    setup(tmp_path, setting="debug")
    assert logging.getLogger().level == logging.DEBUG
    setup(tmp_path, setting="nonsense")
    assert logging.getLogger().level == logging.INFO
    monkeypatch.setenv(logs.LOG_LEVEL_ENV, "warn")
    setup(tmp_path, setting="debug")
    assert logging.getLogger().level == logging.WARNING


def test_the_plugin_host_gets_the_resolved_level_and_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(tmp_path, setting="debug")
    assert logs.child_environment() == {logs.LOG_LEVEL_ENV: "DEBUG", logs.DIAGNOSTIC_ENV: "0"}
    diagnostic(True, monkeypatch)
    assert logs.child_environment()[logs.DIAGNOSTIC_ENV] == "1"


def test_setup_again_replaces_its_handlers(tmp_path: Path) -> None:
    setup(tmp_path)
    path = setup(tmp_path)
    logging.getLogger("komadirector").info("once")
    assert text_of(path).count("once") == 1


def test_log_folder_from_the_environment_else_the_config_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(logs.LOG_DIR_ENV, str(tmp_path / "L"))
    assert logs.log_dir() == tmp_path / "L"
    monkeypatch.delenv(logs.LOG_DIR_ENV)
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "C"))
    assert logs.log_dir() == tmp_path / "C" / "logs"


def test_each_lifetime_has_its_own_file_and_old_lifetimes_are_pruned(tmp_path: Path) -> None:
    assert logs.lifetime_file_name(pid=1) != logs.lifetime_file_name(pid=2)  # two cores never share one
    for i in range(14):
        (tmp_path / f"core-20260101-0000{i:02d}-1.log").write_text("x")
    (tmp_path / "core-20260101-000000-1.log.1").write_text("x")
    (tmp_path / "shell-20260101-000000-1.log").write_text("x")
    setup(tmp_path)
    cores = sorted(p.name for p in tmp_path.glob("core-*.log"))
    assert len(cores) == logs.KEEP_LIFETIMES
    assert "core-20260101-000013-1.log" in cores and "core-20260101-000000-1.log" not in cores
    assert not (tmp_path / "core-20260101-000000-1.log.1").exists()
    assert (tmp_path / "shell-20260101-000000-1.log").exists()


def test_pruning_is_best_effort_and_counts_backups_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "core-20250101-000000-1.log.1").write_text("x")  # a copy without its file
    for i in range(logs.KEEP_LIFETIMES):
        (tmp_path / f"core-20260101-0000{i:02d}-1.log").write_text("x")
    (tmp_path / "core-20200101-000000-1.log").mkdir()  # a folder with a run's name: never deleted
    logs.prune(tmp_path)
    assert not (tmp_path / "core-20250101-000000-1.log.1").exists()
    assert (tmp_path / "core-20200101-000000-1.log").is_dir()

    # Two runs in the same second: the one written last is newer, whatever its pid.
    import os

    (tmp_path / "core-20270101-000000-9.log").write_text("x")
    os.utime(tmp_path / "core-20270101-000000-9.log", (1, 1))
    (tmp_path / "core-20270101-000000-10.log").write_text("x")
    logs.prune(tmp_path, keep=1)
    assert (tmp_path / "core-20270101-000000-10.log").exists()
    assert not (tmp_path / "core-20270101-000000-9.log").exists()

    # A file that cannot be deleted does not stop the others (nor setup).
    for i in range(3):
        (tmp_path / f"core-20280101-0000{i:02d}-1.log").write_text("x")
    real_unlink = Path.unlink

    def deny(self: Path, missing_ok: bool = False) -> None:
        if self.name == "core-20280101-000000-1.log":
            raise PermissionError("held")
        real_unlink(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", deny)
    logs.prune(tmp_path, keep=1)
    assert (tmp_path / "core-20280101-000000-1.log").exists()
    assert not (tmp_path / "core-20280101-000001-1.log").exists()


# ------------------------------------------------------------------ handler failures


def test_a_file_that_cannot_be_written_at_setup_means_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "lifetime_file_name", lambda: "core-fixed.log")
    (tmp_path / "core-fixed.log").mkdir()  # exists, cannot be opened for append
    assert logs.setup_logging(folder=tmp_path, stderr=False) is None
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert logs.setup_logging(folder=blocker / "logs", stderr=False) is None


def test_a_write_failure_prints_a_code_never_the_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    logs.register_secret("b1-opaque-sentinel-0001")
    path = setup(tmp_path)
    path.unlink(missing_ok=True)
    path.mkdir()  # the file turned into a folder after startup: every write fails
    logging.getLogger("komadirector").warning("leaking b1-opaque-sentinel-0001 and raw-b1-marker")
    logs._stderr.drain()
    err = capsys.readouterr().err
    assert "E_LOG_WRITE" in err
    assert "b1-opaque-sentinel-0001" not in err and "raw-b1-marker" not in err
    files = "".join(text_of(p) for p in tmp_path.rglob("*") if p.is_file())
    assert "b1-opaque-sentinel-0001" not in files


def test_the_stderr_handler_failure_prints_a_code_never_the_record(
    capsys: pytest.CaptureFixture[str],
) -> None:
    handler = logs.QueueStderrHandler()
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "secret %s", ("raw-b1-stderr",), None)
    try:
        raise OSError("disk")
    except OSError:
        handler.handleError(record)
    handler.drain()
    err = capsys.readouterr().err
    assert "E_LOG_WRITE" in err and "raw-b1-stderr" not in err and "secret" not in err


def test_stderr_gets_warnings_only_while_the_file_gets_everything(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = logs.setup_logging(folder=tmp_path, stderr=True)
    assert path is not None
    logging.getLogger("komadirector").info("quiet line")
    logging.getLogger("komadirector").warning("loud line")
    for handler in logs._installed:
        if isinstance(handler, logs.QueueStderrHandler):
            handler.drain()
    err = capsys.readouterr().err
    assert "loud line" in err and "quiet line" not in err
    assert "quiet line" in text_of(path) and "loud line" in text_of(path)


def test_an_unread_stderr_pipe_never_blocks_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    class Blocked:
        def write(self, text: str) -> int:
            release.wait()
            return len(text)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sys, "stderr", Blocked())
    handler = logs.QueueStderrHandler(maxsize=10)
    handler.setFormatter(logging.Formatter("%(message)s"))
    started = time.monotonic()
    for i in range(1000):
        handler.emit(logging.LogRecord("x", logging.WARNING, __file__, 1, f"w{i}", None, None))
    assert time.monotonic() - started < 2
    assert handler.dropped > 900
    release.set()
    handler.drain()


def test_a_handler_failure_never_waits_on_a_blocked_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixed failure notice is queued like any stderr line, never written by the caller."""
    release = threading.Event()

    class Blocked:
        def write(self, text: str) -> int:
            release.wait()
            return len(text)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sys, "stderr", Blocked())
    writer = logs._StderrWriter(maxsize=2)
    monkeypatch.setattr(logs, "_stderr", writer)
    handler = logs.LifetimeFileHandler(Path("unused"))
    started = time.monotonic()
    for _ in range(5):
        writer.offer("filler\n")  # the writer thread is stuck on the first; the queue fills up
        handler._last_error = 0.0
        try:
            raise OSError("disk")
        except OSError:
            handler.handleError(logging.LogRecord("x", logging.ERROR, __file__, 1, "m", None, None))
    assert time.monotonic() - started < 1
    release.set()
    writer.drain()


def test_setting_up_again_starts_no_new_stderr_thread(tmp_path: Path) -> None:
    logs.setup_logging(folder=tmp_path, stderr=True)
    before = sum(t.name == "log-stderr" for t in threading.enumerate())
    for _ in range(3):
        logs.setup_logging(folder=tmp_path, stderr=True)
    assert sum(t.name == "log-stderr" for t in threading.enumerate()) == before


def test_the_file_is_capped_in_bytes_with_one_copy(tmp_path: Path) -> None:
    path = setup(tmp_path)
    next(h for h in logs._installed if isinstance(h, logs.LifetimeFileHandler)).max_bytes = 2_000
    for i in range(200):
        logging.getLogger("komadirector").info("line %03d %s", i, "€" * 30)  # 3 bytes per character
    files = sorted(p for p in tmp_path.iterdir() if p.name.startswith(path.name))
    assert [p.name for p in files] == [path.name, path.name + ".1"]
    assert all(p.stat().st_size <= 2_000 for p in files)
    assert "line 199" in text_of(path)


def test_a_huge_record_is_redacted_whole_then_cut(tmp_path: Path) -> None:
    logs.register_secret("cut-boundary-secret-0042")
    path = setup(tmp_path)
    message = "x" * (logs.MAX_RECORD_CHARS - 60) + "cut-boundary-secret-0042" + "y" * 1000
    logging.getLogger("komadirector").info("%s", message)
    line = text_of(path).splitlines()[-1]
    assert line.endswith("… (truncated)") and len(line) <= logs.MAX_RECORD_CHARS + 20
    assert "cut-bou" not in line  # no prefix of the secret survives the cut


def test_a_failed_rotation_stops_growth_and_counts_what_was_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = setup(tmp_path)
    handler = next(h for h in logs._installed if isinstance(h, logs.LifetimeFileHandler))
    handler.max_bytes = 1_000

    def deny(*_: object) -> None:
        raise PermissionError("held by another program")

    monkeypatch.setattr("komadirector.logs.os.replace", deny)
    for i in range(100):
        logging.getLogger("komadirector").info("filler %03d %s", i, "z" * 40)
    assert path.stat().st_size <= 1_000 and handler.dropped > 0
    monkeypatch.undo()
    handler._retry_at = 0
    logging.getLogger("komadirector").info("after the lock")
    assert "records dropped" in text_of(path) and "after the lock" in text_of(path)
    assert path.stat().st_size <= 1_000  # the notice counts towards the cap too
    assert handler.dropped == 0


def test_a_removed_folder_is_created_again(tmp_path: Path) -> None:
    path = setup(tmp_path / "logs")
    shutil.rmtree(tmp_path / "logs")
    logging.getLogger("komadirector").info("back again")
    assert "back again" in text_of(path)


def test_the_file_is_not_held_open_between_lines(tmp_path: Path) -> None:
    path = setup(tmp_path)
    logging.getLogger("komadirector").info("one line")
    path.rename(tmp_path / "moved.log")  # Windows refuses this while a file is open
    (tmp_path / "moved.log").unlink()
    logging.getLogger("komadirector").info("next line")
    assert "next line" in text_of(path)


def test_one_record_is_one_physical_line(tmp_path: Path) -> None:
    path = setup(tmp_path)
    logging.getLogger("komadirector").info("first\nINFO    core fake: forged\r\x1b[31mred\u2028end")
    lines = text_of(path).splitlines()
    assert len(lines) == 1
    assert "first\\nINFO" in lines[0] and "\\r\\x1b[31mred\\u2028end" in lines[0]


# --------------------------------------------------------------------------- diagnostic mode


def test_raw_records_are_left_out_unless_diagnostic_mode_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = setup(tmp_path)
    logger = logging.getLogger("komadirector.plugins.runners")
    logs.log_child_line(logger, "plugin:fake", "raw-child-off")
    logger.info("%s", "raw-extra-off", extra={"raw": True})
    logger.info("structured-line")
    assert "raw-child-off" not in text_of(path) and "raw-extra-off" not in text_of(path)
    assert "structured-line" in text_of(path)

    diagnostic(True, monkeypatch)
    logs.register_secret("raw-child-secret-77")
    logs.log_child_line(logger, "plugin:fake", "WARNING raw-child-on raw-child-secret-77")
    logs.log_child_line(logger, "plugin:fake", "x" * (logs.MAX_CHILD_LINE_CHARS + 1))
    text = text_of(path)
    assert "diagnostic mode on" in text
    child = next(line for line in text.splitlines() if "raw-child-on" in line)
    assert child.split()[1:3] == ["WARNING", "plugin:fake"]
    assert "raw-child-secret-77" not in child and logs.REDACTED in child
    assert f"a line of {logs.MAX_CHILD_LINE_CHARS + 1} characters" in text

    diagnostic(False, monkeypatch)
    logs.log_child_line(logger, "plugin:fake", "raw-child-off-again")
    assert "raw-child-off-again" not in text_of(path) and "diagnostic mode off" in text_of(path)


def test_the_environment_wins_over_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    assert logs.apply_diagnostic_setting(True) is True
    assert logs.apply_diagnostic_setting(False) is False
    monkeypatch.setenv(logs.DIAGNOSTIC_ENV, "0")
    assert logs.apply_diagnostic_setting(True) is False
    monkeypatch.setenv(logs.DIAGNOSTIC_ENV, "1")
    assert logs.apply_diagnostic_setting(False) is True


def test_exception_messages_only_in_diagnostic_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = setup(tmp_path)
    message = "exc-message-" + "marker with Bearer abcdefghijklmnop"  # not in the source line a frame shows
    log = logging.getLogger("komadirector.test")
    try:
        raise ValueError(message)
    except ValueError as e:
        sys.excepthook(*sys.exc_info())
        assert logs.describe_error(e) == "ValueError"
        logs.log_error_detail(log, e)
    text = text_of(path)
    assert "CRITICAL" in text and "uncaught exception" in text and "ValueError" in text
    # Frames as `file.py:line` only: no folders, function names, source lines or message.
    assert "  test_logs.py:" in text and "test_exception_messages_only_in_diagnostic_mode" not in text
    assert "exc-message-marker" not in text
    assert str(Path(__file__).parent) not in text and "raise ValueError" not in text  # no paths, no source

    diagnostic(True, monkeypatch)
    try:
        raise ValueError(message)
    except ValueError as e:
        sys.excepthook(*sys.exc_info())
        # The category never depends on the mode; the message is a separate raw record.
        assert logs.describe_error(e) == "ValueError"
        logs.log_error_detail(log, e)
    text = text_of(path)
    assert "ValueError: exc-message-marker" in text and "abcdefghijklmnop" not in text


def test_an_error_detail_is_admitted_by_the_mode_when_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The raw record carries the message, and the filter decides when it is written: a
    detail built while diagnostic mode was on is dropped once the mode is off."""
    path = setup(tmp_path)
    diagnostic(True, monkeypatch)
    error = OSError("detail-marker C:/Users/someone")
    diagnostic(False, monkeypatch)
    logs.log_error_detail(logging.getLogger("komadirector.test"), error)
    assert "detail-marker" not in text_of(path)


def test_describe_os_error_includes_kind_and_numeric_codes_without_paths() -> None:
    """`describe_os_error` reports error type, kind, and numeric errno/winerror only."""
    import errno as errno_mod

    secret_path = "C:/Users/alice/secret-project/panel-01.png"
    secret_msg = "secret-os-message-text"
    err: Any = OSError(errno_mod.ENOSPC, secret_msg, secret_path)
    err.winerror = 112
    text = logs.describe_os_error(err, kind="disk_full")
    assert text == f"OSError, kind=disk_full, errno={errno_mod.ENOSPC}, winerror=112"
    assert secret_path not in text and "panel-01.png" not in text and secret_msg not in text

    perm = PermissionError(errno_mod.EACCES, secret_msg, secret_path)
    assert (
        logs.describe_os_error(perm, kind="other") == f"PermissionError, kind=other, errno={errno_mod.EACCES}"
    )
    assert logs.describe_os_error(OSError(secret_msg), kind="short_write") == "OSError, kind=short_write"

    class _Base(OSError):
        pass

    class _Nested(_Base):
        pass

    class Mixin:
        pass

    class _WithMixin(Mixin, OSError):
        pass

    class _PrivatePerm(PermissionError):
        pass

    assert logs.describe_os_error(_Nested(secret_msg), kind="size_changed") == "OSError, kind=size_changed"
    assert logs.describe_os_error(_WithMixin(secret_msg), kind="other") == "OSError, kind=other"
    assert logs.describe_os_error(_PrivatePerm(secret_msg), kind="other") == "PermissionError, kind=other"


def test_job_failures_log_a_category_and_the_text_only_in_diagnostic_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import BaseModel

    from komadirector import plugins as pl
    from komadirector.jobs import JobQueue

    class Settings(BaseModel):
        pass

    class Failing:
        id = "preprocess.fake-failing"
        version = "1"
        role = pl.Role.PREPROCESS
        capabilities = frozenset[str]()
        settings_schema = Settings

        def health(self) -> pl.Health:
            return pl.Health.ok("ready")

        def run(self, job: pl.Job, settings: BaseModel, progress: pl.Progress) -> pl.Result:
            return pl.Result.failure("service said job-text-marker")

    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [Failing()]])
    queue = JobQueue(registry)
    image = tmp_path / "in.bin"
    image.write_bytes(b"x")
    path = setup(tmp_path / "logs")
    for on in (False, True):
        diagnostic(on, monkeypatch)
        info = queue.submit(
            "preprocess.fake-failing", pl.PreprocessInput(image=image), output_root=tmp_path / "runs"
        )
        queue.wait(info.id, timeout=10)
        text = text_of(path)
        assert "job failed: preprocess.fake-failing (plugin failure)" in text
        assert ("job-text-marker" in text) is on
    queue.shutdown()


def test_plugin_health_and_load_problems_log_categories_not_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from komadirector import plugins as pl
    from komadirector.api.plugin_health import PluginHealthCache
    from komadirector.plugins.registry import LoadProblem, Source, _log_problem

    class Plugin:
        id = "generate.fake-remote"

    path = setup(tmp_path)
    cache = PluginHealthCache()
    cache._record(
        Plugin(),  # type: ignore[arg-type]
        pl.Health(status=pl.HealthStatus.UNAVAILABLE, message="body health-text-marker"),
        (0, 0),
    )
    problem = LoadProblem(
        Source.FOLDER,
        str(tmp_path / "private" / "x.plugin.json"),
        "KeyError: env input-marker ValueError",  # the category comes from `kind`, never the text
        "ValidationError",
    )
    _log_problem("plugin not loaded", problem)
    text = text_of(path)
    assert "plugin generate.fake-remote is unavailable (unavailable)" in text
    assert "plugin not loaded (folder x.plugin.json): ValidationError" in text
    assert "health-text-marker" not in text and "input-marker" not in text and "private" not in text
    diagnostic(True, monkeypatch)
    _log_problem("plugin not loaded", problem)
    assert "input-marker" in text_of(path)


# -------------------------------------------------------------------- credentials the app declares


def test_manifest_credentials_and_remote_tokens_are_registered_before_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from komadirector.plugins.runners import Manifest, ProcessPlugin, RemotePlugin

    process = ProcessPlugin(
        Manifest(
            id="preprocess.fake-env",
            runner="process",
            target="x.py:P",
            env={
                "SERVICE_TOKEN": "manifest-cred-0001",
                "MODE": "fast",
                logs.LOG_LEVEL_ENV: "CRITICAL",  # the app's keys: the manifest cannot change them
                logs.DIAGNOSTIC_ENV: "1",
            },
        ),
        tmp_path,
    )
    env = process._environment()
    assert env["SERVICE_TOKEN"] == "manifest-cred-0001"
    assert env[logs.LOG_LEVEL_ENV] != "CRITICAL" and env[logs.DIAGNOSTIC_ENV] == "0"
    monkeypatch.setenv("REMOTE_ONLY_TOKEN_NAME", "remote-cred-0002")
    remote = RemotePlugin(
        Manifest(
            id="generate.fake-remote",
            runner="remote",
            url="http://127.0.0.1:9",
            token_env="REMOTE_ONLY_TOKEN_NAME",
        )
    )
    assert remote._headers() == {"Authorization": "Bearer remote-cred-0002"}
    out = logs.redact("echo manifest-cred-0001 remote-cred-0002 fast")
    assert out == f"echo {logs.REDACTED} {logs.REDACTED} fast"


def test_manifest_secret_env_marks_short_credentials(tmp_path: Path) -> None:
    """A value the manifest lists in `secretEnv` is a credential whatever its length
    and its name: a 5-character one is replaced anywhere, a 3-character one as a whole token."""
    from komadirector.plugins.runners import Manifest, ProcessPlugin

    process = ProcessPlugin(
        Manifest.model_validate(
            {
                "id": "preprocess.fake-short",
                "runner": "process",
                "target": "x.py:P",
                "env": {"SERVICE_AUTH": "Qk7zW", "SERVICE_PIN": "x9Q", "MODE": "fast"},
                "secretEnv": ["SERVICE_AUTH", "SERVICE_PIN"],
            }
        ),
        tmp_path,
    )
    process._environment()
    assert (
        logs.redact("auth Qk7zW pin x9Q mode fast") == f"auth {logs.REDACTED} pin {logs.REDACTED} mode fast"
    )
    assert logs.redact("pre-Qk7zW-post") == f"pre-{logs.REDACTED}-post"  # 4+ characters: anywhere
    assert logs.redact("ax9Qb") == "ax9Qb"  # under 4: only as a whole token
    process.close()


def test_manifest_ordinary_values_are_never_redacted(tmp_path: Path) -> None:
    """In a manifest with `secretEnv`, an `env` value under an ordinary name that is not
    listed is not a credential whatever its length: `starting` stays in every record."""
    from komadirector.plugins.runners import Manifest, ProcessPlugin

    process = ProcessPlugin(
        Manifest(
            id="preprocess.fake-ordinary",
            runner="process",
            target="x.py:P",
            env={"STATUS_WORD": "starting", "SERVICE_CONFIG": "ordinary-long-value-0010"},
            secret_env=[],  # uses the explicit list (none): no 8-character rule
        ),
        tmp_path,
    )
    process._environment()
    line = "render starting with ordinary-long-value-0010"
    assert logs.redact(line) == line
    process.close()


def test_manifest_secret_env_counts_an_inherited_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a `secretEnv` name the process inherits from the core's environment counts too."""
    from komadirector.plugins.runners import Manifest, ProcessPlugin

    monkeypatch.setenv("INHERITED_PASSPHRASE_HOLDER", "inh3r1t")
    process = ProcessPlugin(
        Manifest(
            id="preprocess.fake-inherit",
            runner="process",
            target="x.py:P",
            secret_env=["INHERITED_PASSPHRASE_HOLDER", "NOT_SET_ANYWHERE"],
        ),
        tmp_path,
    )
    process._environment()
    assert logs.redact("got inh3r1t") == f"got {logs.REDACTED}"
    process.close()


def test_manifest_secret_env_must_be_names() -> None:
    """`secretEnv` holds environment variable names, never values."""
    from pydantic import ValidationError

    from komadirector.plugins.runners import Manifest

    with pytest.raises(ValidationError):
        Manifest.model_validate({"id": "preprocess.x", "runner": "process", "secretEnv": ["not a name"]})


def test_manifest_credentials_are_released_when_the_plugin_closes(tmp_path: Path) -> None:
    """Manifest credentials are registered for the plugin's lifetime, not the core's:
    `close` releases them, and a form also registered for good (or by another plugin) stays."""
    from komadirector.plugins.runners import Manifest, ProcessPlugin

    def plugin(pid: str, env: dict[str, str]) -> ProcessPlugin:
        return ProcessPlugin(
            Manifest(id=pid, runner="process", target="x.py:P", env=env, secret_env=list(env)), tmp_path
        )

    first = plugin("preprocess.fake-first", {"A_AUTH": "lifetime-cred-0011", "B_AUTH": "shared-cred-0012"})
    second = plugin("preprocess.fake-second", {"C_AUTH": "shared-cred-0012"})
    logs.register_secret("permanent-and-manifest-0013")
    third = plugin("preprocess.fake-third", {"D_AUTH": "permanent-and-manifest-0013"})
    for p in (first, second, third):
        p._environment()
    line = "lifetime-cred-0011 shared-cred-0012 permanent-and-manifest-0013"
    assert logs.redact(line) == " ".join([logs.REDACTED] * 3)
    first.close()
    assert logs.redact(line) == f"lifetime-cred-0011 {logs.REDACTED} {logs.REDACTED}"
    second.close()
    third.close()
    assert logs.redact(line) == f"lifetime-cred-0011 shared-cred-0012 {logs.REDACTED}"
    logs.release_secrets("never-registered")  # releasing an unknown scope changes nothing


def test_serve_registers_its_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from komadirector.__main__ import TOKEN_ENV, _take_token

    monkeypatch.setenv(TOKEN_ENV, "serve-token-from-env-0003")
    token, generated = _take_token(lambda: "unused")
    assert (token, generated) == ("serve-token-from-env-0003", False)
    assert TOKEN_ENV not in __import__("os").environ
    assert logs.redact("t=serve-token-from-env-0003") == f"t={logs.REDACTED}"
    token, generated = _take_token(lambda: "generated-token-0004")
    assert generated and logs.redact(token) == logs.REDACTED


def test_secrets_handed_over_by_the_shell_never_reach_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from komadirector.connections import ConnectionsStore

    monkeypatch.delenv("KOMADIRECTOR_COMFYUI_TOKEN", raising=False)
    path = setup(tmp_path)
    diagnostic(True, monkeypatch)  # a plugin's records are written only in diagnostic mode
    store = ConnectionsStore()
    store.set_secrets({"KOMADIRECTOR_COMFYUI_TOKEN": "handed-over-opaque-zz9"})
    try:
        logger = logging.getLogger("komadirector_comfyui.client")
        logger.info("connecting with handed-over-opaque-zz9")
        logger.info("headers %s", {"X-Custom": "handed-over-opaque-zz9"})
    finally:
        store.set_secrets({"KOMADIRECTOR_COMFYUI_TOKEN": None})  # not left in the environment of later tests
    text = text_of(path)
    assert "handed-over-opaque-zz9" not in text and text.count(logs.REDACTED) >= 2


# -------------------------------------------------------------------------------------- redaction


def _cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"]
    return cases


def unmark(text: object) -> str:
    return str(text).replace("~", "")


@pytest.mark.parametrize("case", _cases(), ids=lambda c: str(c["name"]))
def test_redaction_cases_shared_with_the_shell(case: dict[str, Any]) -> None:
    for value in case.get("register", []):
        logs.register_secret(unmark(value))
    text = unmark(case["input"])
    for key, (part, times) in case.get("expand", {}).items():
        text = text.replace(key, part * times)
    out = logs.redact(text)
    for secret in case["gone"]:
        assert unmark(secret) not in out, out
    for kept in case.get("kept", []):
        assert unmark(kept) in out, out
    if case["gone"]:
        assert logs.REDACTED in out


def test_short_registered_values_are_replaced_only_as_a_whole_token() -> None:
    logs.register_secret("q7z")
    assert logs.redact("id q7z, xq7zx") == f"id {logs.REDACTED}, xq7zx"


def test_redaction_stays_linear_on_long_hostile_lines() -> None:
    hostile = [
        "x" * 100_000 + "=",
        "a" * 100_000 + "token=",
        "Authorization: x" + "\n y" * 30_000,
        '\\"' * 30_000,
        "https://" + "u" * 100_000 + "@h",
        "a.b-c_d" * 30_000,
        "token" * 40_000,
        "x_token_y." * 20_000 + "=",
        "--token-ish" * 15_000,
        # A hyphen after a dot inside one token is not a new flag start (no keyword anywhere).
        " -a" + ".-a" * 40_000,
        "x" + ".-" * 50_000 + " v",
        "--a" + ".--b" * 30_000 + " value",
        ("api_key" + "-" * 50) * 3_000 + ":",
        "https://" + "u" * 100_000,
    ]
    for line in hostile:
        started = time.monotonic()
        logs.redact(line)
        assert time.monotonic() - started < 2, line[:40]


def test_the_settings_api_turns_diagnostic_mode_on_and_off(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from komadirector import settings as st
    from komadirector.api import ApiConfig, CoreState, create_app

    auth = {"Authorization": "Bearer diag-test-token-0005"}
    state = CoreState(settings=st.SettingsStore(tmp_path / "cfg"))
    with TestClient(
        create_app(ApiConfig(token="diag-test-token-0005", allowed_hosts=["testserver"]), state)
    ) as c:
        assert (
            c.put(f"/settings/values/{logs.DIAGNOSTIC_SETTING}", json=True, headers=auth).status_code == 200
        )
        assert logs.diagnostic() is True
        view = c.put(f"/settings/values/{logs.DIAGNOSTIC_SETTING}", json=False, headers=auth)
        assert view.status_code == 200
        assert logs.diagnostic() is False
        assert view.json()["diagnosticLogging"] == {"on": False, "source": "setting"}
        c.put(f"/settings/values/{logs.DIAGNOSTIC_SETTING}", json=True, headers=auth)
        assert c.delete(f"/settings/values/{logs.DIAGNOSTIC_SETTING}", headers=auth).status_code == 200
        assert logs.diagnostic() is False


def test_the_settings_view_reports_an_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BL3: the UI shows the mode in effect and that the setting cannot change it."""
    from fastapi.testclient import TestClient

    from komadirector import settings as st
    from komadirector.api import ApiConfig, CoreState, create_app

    auth = {"Authorization": "Bearer diag-test-token-0006"}
    monkeypatch.setenv(logs.DIAGNOSTIC_ENV, "1")
    state = CoreState(settings=st.SettingsStore(tmp_path / "cfg"))
    with TestClient(
        create_app(ApiConfig(token="diag-test-token-0006", allowed_hosts=["testserver"]), state)
    ) as c:
        view = c.put(f"/settings/values/{logs.DIAGNOSTIC_SETTING}", json=False, headers=auth).json()
        assert view["diagnosticLogging"] == {"on": True, "source": "environment"}
        assert logs.diagnostic() is True


def test_concurrent_mode_changes_leave_the_setting_and_the_mode_in_step(tmp_path: Path) -> None:
    from komadirector import settings as st

    store = st.SettingsStore(tmp_path / "cfg")

    def change(value: bool) -> None:
        logs.change_diagnostic_setting(lambda: store.set_value(logs.DIAGNOSTIC_SETTING, value), value)

    threads = [threading.Thread(target=change, args=(i % 2 == 0,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert store.get().values[logs.DIAGNOSTIC_SETTING] is logs.diagnostic()


# ------------------------------------------------------------- default logs: structured only (BL1)


def test_default_logs_admit_only_the_cores_own_structured_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    path = setup(tmp_path)
    logging.getLogger("httpx").info("HTTP Request: GET http://x/?q=lib-text-marker")
    logging.getLogger("komadirector_webcodecs.plugin").warning("plugin-text-marker C:/Users/someone")
    logging.getLogger("uvicorn.error").error("uvicorn-text-marker")
    logging.getLogger("py.warnings").warning("warning-text-marker")  # where captureWarnings sends them
    logging.getLogger("komadirector.jobs").warning("failed (%s)", OSError("exc-arg-marker"))
    logging.getLogger("komadirector.jobs").info("structured-marker")
    text = text_of(path)
    for marker in ("lib-text-marker", "plugin-text-marker", "uvicorn-text-marker", "warning-text-marker"):
        assert marker not in text
    assert "failed (OSError)" in text and "exc-arg-marker" not in text
    assert "structured-marker" in text

    diagnostic(True, monkeypatch)
    logging.getLogger("httpx").info("HTTP Request: lib-text-on")
    logging.getLogger("komadirector.jobs").warning("failed (%s)", OSError("exc-arg-on"))
    assert "lib-text-on" in text_of(path) and "exc-arg-on" in text_of(path)


def test_child_lines_the_redactor_cannot_parse_are_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Continuation lines (with or without a header before them) and nested escaped quotes
    are replaced by notes in every child source, not redacted in part."""
    path = setup(tmp_path)
    diagnostic(True, monkeypatch)
    logger = logging.getLogger("komadirector.plugins.runners")
    lines = (
        "  response=folded-cred-marker",  # a fold whose header line was never seen
        "\tnonce=tab-fold-marker",
        "Authorization: Digest a=1\r response=cr-fold-marker",
        '{\\"x\\": \\"{\\\\\\"client_secret\\\\\\": \\\\\\"a\\\\\\\\\\\\\\"nested-quote-marker\\\\\\"}\\"}',
        "next-line-marker",
    )
    for line in lines:
        logs.log_child_line(logger, "plugin:fold", line)
    text = text_of(path)
    for marker in ("folded-cred-marker", "tab-fold-marker", "cr-fold-marker", "nested-quote-marker"):
        assert marker not in text
    assert text.count(logs.CONTINUATION_NOTE) == 3 and logs.NESTED_ESCAPE_NOTE in text
    assert "next-line-marker" in text


def test_a_child_tail_keeps_what_a_log_record_may_keep() -> None:
    """The tail that explains a process death never replays a continuation line."""
    from collections import deque

    tail: deque[str] = deque(maxlen=5)
    for line in ("Authorization: Digest a=1,", "  response=tail-fold-marker", "\tmore", "", "boom"):
        logs.keep_child_line(tail, line)
    assert list(tail) == [f"Authorization: {logs.REDACTED}", logs.CONTINUATION_NOTE, "boom"]
    assert logs.child_line_text("x" * (logs.MAX_CHILD_LINE_CHARS + 1)) == (
        f"(a line of {logs.MAX_CHILD_LINE_CHARS + 1} characters, not logged)"
    )
    assert logs.child_line_text('{\\"token\\": \\"plain\\"}') == '{\\"token\\": \\"plain\\"}'


def test_a_child_tail_is_redacted_when_kept() -> None:
    """A tail becomes job-error and health text (API, UI, records), so what it keeps is
    redacted as it is kept, while the values are still registered: a credential the child prints is
    never retained, even after its registration is released."""
    tail: list[str] = []
    logs.register_secret("tail-kept-cred-0014", scope="test-tail")
    logs.keep_child_line(tail, "error: tail-kept-cred-0014 rejected")
    logs.keep_child_line(tail, "retry with api_key=shape-only-value")
    logs.release_secrets("test-tail")
    assert tail == [f"error: {logs.REDACTED} rejected", f"retry with api_key={logs.REDACTED}"]


def test_a_dying_process_plugin_never_returns_a_credential(tmp_path: Path) -> None:
    """A real process plugin that prints its manifest credentials on stderr and dies;
    the error that explains the death (job error, health message) holds none of them."""
    from komadirector.plugins.runners import Manifest, PluginUnavailableError, ProcessPlugin

    (tmp_path / "dying.py").write_text(
        "import os, sys\n"
        "env = os.environ\n"
        "print('dying-tail', env['DYING_AUTH'], env['DYING_PIN'], file=sys.stderr, flush=True)\n"
        "sys.exit(3)\n",
        encoding="utf-8",
    )
    process = ProcessPlugin(
        Manifest(
            id="preprocess.fake-dying",
            runner="process",
            target="dying.py:P",
            env={"DYING_AUTH": "dying-cred-0015", "DYING_PIN": "d7Y"},
            secret_env=["DYING_AUTH", "DYING_PIN"],
            start_timeout_sec=60,
        ),
        tmp_path,
    )
    with pytest.raises(PluginUnavailableError) as caught:
        process._describe_call()
    process.close()
    message = str(caught.value)
    assert "exit code 3" in message and "dying-tail" in message, message
    assert "dying-cred-0015" not in message and "d7Y" not in message, message
    assert f"dying-tail {logs.REDACTED} {logs.REDACTED}" in message


def test_typed_events_are_kept_in_default_logs(tmp_path: Path) -> None:
    """A built-in runtime's start, exit and spawn failure are typed core records; free text
    in a field is never written."""
    path = setup(tmp_path)
    logs.log_event(logging.INFO, "render.runtime.started", source="render", pid=12, frames=40)
    logs.log_event(logging.WARNING, "render.runtime.spawn-failed", source="render", error="FileNotFoundError")
    logs.log_event(
        logging.INFO, "render.runtime.exited", source="render", pid=12, code=None, note="C:/Users/x y"
    )
    text = text_of(path)
    assert " INFO    render komadirector.events: render.runtime.started pid=12 frames=40" in text
    assert "render.runtime.spawn-failed error=FileNotFoundError" in text
    assert "render.runtime.exited pid=12 code=None note=(text)" in text and "Users" not in text


def test_the_settings_view_reads_the_preference_and_the_mode_together(tmp_path: Path) -> None:
    """GET /settings never pairs an old preference with a new mode."""
    from fastapi.testclient import TestClient

    from komadirector import settings as st
    from komadirector.api import ApiConfig, CoreState, create_app

    auth = {"Authorization": "Bearer diag-test-token-0007"}
    store = st.SettingsStore(tmp_path / "cfg")
    state = CoreState(settings=store)
    stop = threading.Event()

    def flip() -> None:
        value = True
        while not stop.is_set():
            logs.change_diagnostic_setting(partial(store.set_value, logs.DIAGNOSTIC_SETTING, value), value)
            value = not value

    with TestClient(
        create_app(ApiConfig(token="diag-test-token-0007", allowed_hosts=["testserver"]), state)
    ) as c:
        flipper = threading.Thread(target=flip)
        flipper.start()
        try:
            for _ in range(60):
                view = c.get("/settings", headers=auth).json()
                stored = view["values"].get(logs.DIAGNOSTIC_SETTING)
                if stored is not None:
                    assert stored is view["diagnosticLogging"]["on"]
        finally:
            stop.set()
            flipper.join()


# ------------------------------------------------------------------- registered forms (BL4)


def test_registered_values_are_caught_in_the_forms_logs_hold_them() -> None:
    logs.register_secret("multi-line-head-0010\nsecond-line-part-0011\n")
    logs.register_secret("trail/ing space ~0012  ")
    out = logs.redact(
        "a second-line-part-0011 b multi-line-head-0010 c trail%2fing%20space%20~0012 "
        "d b'trail/ing space ~0012' e trail/ing space ~0012"
    )
    for fragment in ("0010", "0011", "0012"):
        assert fragment not in out, out


def test_a_remote_error_body_is_redacted_whole_or_left_out() -> None:
    import httpx

    from komadirector.plugins.runners import Manifest, RemotePlugin

    logs.register_secret("remote-echo-token-0013")
    remote = RemotePlugin(Manifest(id="generate.fake-remote-body", runner="remote", url="http://127.0.0.1:9"))
    short = httpx.Response(500, content=b"bad token remote-echo-token-0013 " + b"z" * 400)
    text = remote._read_capped_error(short)
    assert "remote-echo" not in text and logs.REDACTED in text and text.endswith("(truncated)")
    long = httpx.Response(500, content=b"y" * 4090 + b"remote-echo-token-0013")
    assert "remote-echo" not in remote._read_capped_error(long)
    assert "not shown" in remote._read_capped_error(long)


def test_outside_values_are_one_short_readable_line() -> None:
    assert logs.outside("generate.other") == "'generate.other'"
    assert logs.outside("생성.漫画-é") == "'생성.漫画-é'"
    assert logs.outside("a\r\nb\x1b\x00\x85\u2028\u202e\ud800") == r"'a\r\nb\x1b\x00\x85\u2028\u202e\ud800'"
    assert logs.outside(["a\nb", 1]) == r"['a\nb', 1]"
    assert logs.outside(None) == "None"
    exact = "x" * (logs.OUTSIDE_MAX_CHARS - 2)
    assert logs.outside(exact) == f"'{exact}'"
    cut = logs.outside(exact + "x")
    assert len(cut) == logs.OUTSIDE_MAX_CHARS and cut.endswith("...")
    assert len(logs.outside("\n" * 5000, 20)) == 20


def test_outside_values_are_redacted_before_they_are_cut() -> None:
    """A value cut first would keep the start of a secret that redaction no longer recognises."""
    secret = "outside-registered-value-0123456789"
    logs.register_secret(secret, scope="outside-test")
    try:
        for value in ("x" * 60 + secret, ["x" * 60 + secret]):
            assert "outside-reg" not in logs.outside(value)
    finally:
        logs.release_secrets("outside-test")
