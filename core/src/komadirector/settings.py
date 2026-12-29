"""App-level settings that must survive a shell change.

The UI keeps nothing lasting in browser storage (app/AGENTS.md, shell boundary rule 7). Instead:

- `recentProjects` is maintained by the core when projects are created or opened.
- `values` is a key-value area owned by the UI (preferences, panel layout, ...): any JSON value
  per key, within a size limit. The core reads one of them: `project.reopenLast`, at launch.

The file lives in the OS user config folder (`config_dir()`), never in a project. It holds no
secrets (`AGENTS.md`, principle 7). A corrupt file is moved aside and replaced, so the app still starts. One
that cannot be read right now is left alone: its values count as soon as it can be read.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic.alias_generators import to_camel

from .fileio import REPLACE_RETRY_SECONDS, replace_file, retry_refused
from .project.errors import ProjectError, ProjectWriteError

log = logging.getLogger(__name__)

APP_DIR_NAME = "komadirector"
CONFIG_ENV = "KOMADIRECTOR_CONFIG_DIR"
SETTINGS_FILE = "settings.json"
SETTINGS_VERSION = 1
MAX_RECENT = 10
MAX_VALUES_BYTES = 256 * 1024
MAX_KEY_LENGTH = 128
REOPEN_LAST_KEY = "project.reopenLast"
"""Whether launch reopens the last saved project. On unless the value is `false`."""
ASSISTANT_MODE_KEY = "assistant.mode"
"""The permission mode the assistant dock starts the next agent in. Auto and Accept edits do not
outlive a project switch."""
PROJECT_VIEWS_KEY = "ui.projectViews"
"""The UI's per-project resume views: an object by project folder, most recent first."""
MAX_PROJECT_VIEWS = 20
"""How many of them are kept (`MAX_PROJECT_VIEWS` in the UI's `resume-model.ts`)."""
_SESSION_ONLY_MODES = ("auto", "accept_edits")


class SettingsError(ProjectError):
    """A settings request was invalid (bad key, too large, ...)."""


class SettingsUnreadableError(ProjectWriteError, OSError):
    """settings.json is there but cannot be read, so a change to it was refused and nothing written.

    An `OSError` too, so callers that report a failed settings write report this one the same way.
    """


class _BrokenSettingsError(Exception):
    """settings.json was read, and is not a settings file of this version."""


class _NotChosen:
    """The type of `_NOT_CHOSEN`: None is a choice too (the stored mode was cleared)."""


_NOT_CHOSEN = _NotChosen()


def config_dir() -> Path:
    """The per-user config folder: KOMADIRECTOR_CONFIG_DIR, else the OS convention."""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP_DIR_NAME


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="forbid",
    )


class RecentProject(_Model):
    folder: str
    opened_at: datetime


class AppSettings(_Model):
    version: int = SETTINGS_VERSION
    recent_projects: list[RecentProject] = Field(default_factory=list)
    values: dict[str, JsonValue] = Field(default_factory=dict)


def _same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class SettingsStore:
    """Loads, changes and atomically saves settings.json. Thread-safe.

    Two locks, taken in this order: `_writing` lets one change at a time write the file; `_lock` guards the
    values in memory and is never held during disk work, so reading them, and resetting the assistant mode
    in a project switch, never waits for a slow disk.

    Until the values in memory are the file's (`_in_step`), it was missing or could not be read:

    - A change reads the file first. While that is refused, so is the change (`SettingsUnreadableError`),
      and the file is never moved or written over. Reads try once, without waiting.
    - After a refused read the assistant mode reads as Plan, the most restrictive, since the file may say
      so, unless the user chose one since. A mode of the file's that is for one project session only (Auto,
      Accept edits) is of an earlier one and comes in as manual, whenever the file is read.
    - `on_late_values` is called once, when the file's values were taken after the start and no lock of the
      store is held: whoever read the settings before has defaults.
    """

    def __init__(self, folder: Path | None = None, *, wait: float = REPLACE_RETRY_SECONDS) -> None:
        """Load the settings.

        Args:
            folder: Where settings.json is; `config_dir()` when None.
            wait: How long in seconds a refused read is tried again, now and before a change.
        """
        self.folder = Path(folder) if folder else config_dir()
        self.path = self.folder / SETTINGS_FILE
        self._wait = wait
        self._writing = threading.Lock()
        self._lock = threading.Lock()
        self._settings = AppSettings()
        self.on_late_values: Callable[[], None] = lambda: None
        """Set by the core, to tell clients to read the settings again (class comment)."""
        self._late_values = False
        """Whether `on_late_values` is due. Set and cleared in one turn of `_writing`, so the writer that took
        the values tells of them, after its own save."""
        self._in_step = False
        """Whether `_settings` is what the file says (set under `_writing`; never unset)."""
        self._chosen_mode: str | _NotChosen | None = _NOT_CHOSEN
        """The Manual or Plan (None: cleared) of `keep_assistant_mode`: it goes before a file read later."""
        self._load()

    # -------------------------------------------------------------- load / save

    def _load(self) -> None:
        """Take the file's values at start; defaults when it is missing, broken or cannot be read."""
        deadline = time.monotonic() + self._wait
        try:
            found = self._read(deadline)
        except _BrokenSettingsError:
            try:
                self._move_aside(deadline)
            except OSError as e:
                log.warning(
                    "settings are broken and could not be moved aside (%s): defaults are used, and "
                    "changes are refused until that works",
                    type(e).__name__,
                )
                self._hold_back()
        except OSError as e:
            log.warning(
                "settings are unreadable for now (%s): defaults are used until the file can be read",
                type(e).__name__,
            )
            self._hold_back()
        else:
            if found is not None:
                self._settings = found
                self._in_step = True

    def _read(self, deadline: float) -> AppSettings | None:
        """The file's settings, or None when there is no file.

        Raises:
            OSError: The system still refuses the read at `deadline`.
            _BrokenSettingsError: The file was read and is not valid.
        """
        try:
            raw = retry_refused(deadline, self.path.read_bytes)
        except (FileNotFoundError, NotADirectoryError):
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or data.get("version") != SETTINGS_VERSION:
                raise ValueError("unsupported settings version")
            return AppSettings.model_validate(data)
        except ValueError:  # UnicodeDecodeError, JSONDecodeError and ValidationError are ValueErrors
            raise _BrokenSettingsError from None

    def _move_aside(self, deadline: float) -> None:
        """Keep a broken file as `settings.json.bad-<time>`; raises the OSError when it cannot be moved."""
        backup = self.path.with_name(f"{SETTINGS_FILE}.bad-{int(time.time())}")
        retry_refused(deadline, lambda: os.replace(self.path, backup))
        log.warning("settings were unreadable (broken file): moved to %s", backup.name)

    def _hold_back(self) -> None:
        """The file may say Plan: without a choice of the user's, the mode in memory is that."""
        with self._lock:
            if isinstance(self._chosen_mode, _NotChosen):
                values = {**self._settings.values, ASSISTANT_MODE_KEY: "plan"}
                self._settings = self._settings.model_copy(update={"values": values})

    def _adopt(self, found: AppSettings) -> None:
        """Take the values of a file that could not be read at start (under `_writing`)."""
        with self._lock:
            values = dict(found.values)
            if not isinstance(self._chosen_mode, _NotChosen):
                values.pop(ASSISTANT_MODE_KEY, None)
                if self._chosen_mode is not None:
                    values[ASSISTANT_MODE_KEY] = self._chosen_mode
            elif values.get(ASSISTANT_MODE_KEY) in _SESSION_ONLY_MODES:
                values[ASSISTANT_MODE_KEY] = "manual"
            self._settings = found.model_copy(update={"values": values})
            self._in_step = True
            self._late_values = True
        log.info("settings could be read after the start: their values are in use")

    def _try_file(self) -> None:
        """Before a read of the values: take the file's if it can be read by now. Never waits, neither for
        the file nor for a write on its way, and leaves a broken file to the next change."""
        if self._in_step or not self._writing.acquire(blocking=False):
            return
        try:
            if self._in_step:
                return
            try:
                found = self._read(0)
            except (OSError, _BrokenSettingsError):
                self._hold_back()
                return
            if found is not None:
                self._adopt(found)
            due = self._late_values_due()
        finally:
            self._writing.release()
        if due:
            self.on_late_values()

    def _late_values_due(self) -> bool:
        """Whether this turn took the file's values (under `_writing`); True once."""
        due, self._late_values = self._late_values, False
        return due

    @contextlib.contextmanager
    def _write_turn(self) -> Iterator[None]:
        """Hold `_writing`; after it, also after a failed write, tell of values taken in between."""
        due = False
        try:
            with self._writing:
                try:
                    yield
                finally:
                    due = self._late_values_due()
        finally:
            if due:
                self.on_late_values()

    def _file_first(self) -> bool:
        """Before a write (under `_writing`): take the file's values if they were not read yet.

        A missing file leaves the values in memory as they are. A broken one moved aside does too, but the
        Plan that only stood in for it goes, as when it is moved aside at start.

        Returns:
            Whether the file's values were taken by this call.

        Raises:
            SettingsUnreadableError: The file cannot be read, or is broken and cannot be moved aside.
        """
        if self._in_step:
            return False
        try:
            try:
                found = self._read(0)
            except OSError:
                self._hold_back()  # before the wait: the file may have come after the start
                found = self._read(time.monotonic() + self._wait)
        except _BrokenSettingsError:
            self._hold_back()
            try:
                self._move_aside(time.monotonic() + self._wait)
            except OSError as e:
                raise self._refusal(e) from None
            self._drop_stand_in()
        except OSError as e:
            raise self._refusal(e) from None
        else:
            if found is not None:
                self._adopt(found)
                return True
        return False

    def _drop_stand_in(self) -> None:
        """Undo `_hold_back`: the file was read and says nothing. A mode the user chose stays."""
        with self._lock:
            if isinstance(self._chosen_mode, _NotChosen):
                values = {k: v for k, v in self._settings.values.items() if k != ASSISTANT_MODE_KEY}
                self._settings = self._settings.model_copy(update={"values": values})

    def _refusal(self, error: OSError) -> SettingsUnreadableError:
        log.warning("a settings change was refused: the file cannot be read (%s)", type(error).__name__)
        return SettingsUnreadableError("the app settings file cannot be read right now; try again later")

    def _change(
        self,
        change: Callable[[AppSettings], AppSettings],
        late: Callable[[AppSettings], AppSettings] | None = None,
    ) -> None:
        """Write the settings as `change` makes them, then change them in memory; a failed write changes
        nothing. `change` is applied again to the values of that moment, so a mode reset made during the
        write is kept (`reset_session_assistant_mode`; its own write follows).
        `late` goes in place of `change` when this is the write that first takes the file's values."""
        with self._write_turn():
            if self._file_first() and late is not None:
                change = late
            with self._lock:
                changed = change(self._settings)
            self._save(changed)
            with self._lock:
                self._settings = change(self._settings)
                self._in_step = True

    def _save(self, settings: AppSettings) -> None:
        """Replace settings.json with `settings` (under `_writing`)."""
        self.folder.mkdir(parents=True, exist_ok=True)
        text = json.dumps(settings.model_dump(mode="json", by_alias=True), ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=self.folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text + "\n")
                f.flush()
                os.fsync(f.fileno())
            replace_file(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # -------------------------------------------------------------- reading

    def get(self) -> AppSettings:
        """A copy of the settings: the file's, or defaults while it cannot be read (class comment)."""
        self._try_file()
        with self._lock:
            return self._settings.model_copy(deep=True)

    # -------------------------------------------------------------- recent projects

    def touch_recent(self, folder: Path) -> None:
        """Put `folder` first in the recent list (called when a project is created or opened)."""
        path = str(Path(folder).resolve())
        entry = RecentProject(folder=path, opened_at=datetime.now(UTC))

        def change(s: AppSettings) -> AppSettings:
            rest = [r for r in s.recent_projects if not _same_folder(r.folder, path)]
            return s.model_copy(update={"recent_projects": [entry, *rest][:MAX_RECENT]})

        self._change(change)

    def project_to_reopen(self) -> Path | None:
        """The project launch reopens: the newest Recent entry.

        None when `project.reopenLast` is false, and while settings.json cannot be read: the choice is made
        once, at launch. Whether the folder still holds a project is the caller's question.
        """
        self._try_file()
        with self._lock:
            if self._settings.values.get(REOPEN_LAST_KEY) is False or not self._settings.recent_projects:
                return None
            return Path(self._settings.recent_projects[0].folder)

    def forget_recent(self, folder: str) -> None:
        """Take `folder` out of the recent list."""

        def change(s: AppSettings) -> AppSettings:
            kept = [r for r in s.recent_projects if not _same_folder(r.folder, folder)]
            return s.model_copy(update={"recent_projects": kept})

        self._change(change)

    # -------------------------------------------------------------- UI values

    def set_value(self, key: str, value: JsonValue) -> None:
        """Store one UI value; `SettingsError` for a bad key or too much data, which changes nothing.

        The UI writes `ui.projectViews` whole and unasked. When that write is the one that first takes the
        file's values, it was made without them, so the stored views of other projects are kept.
        """
        _check_key(key)

        def put(s: AppSettings, value: JsonValue) -> AppSettings:
            values = {**s.values, key: value}
            size = len(json.dumps(values, ensure_ascii=False).encode("utf-8"))
            if size > MAX_VALUES_BYTES:
                raise SettingsError(f"settings values would be {size} bytes (limit {MAX_VALUES_BYTES})")
            return s.model_copy(update={"values": values})

        def merged(s: AppSettings) -> AppSettings:
            return put(s, _with_stored_views(value, s.values.get(key)))

        self._change(lambda s: put(s, value), merged if key == PROJECT_VIEWS_KEY else None)

    def reset_session_assistant_mode(self) -> bool:
        """Turn a stored Auto or Accept edits assistant mode back to manual.

        Both let changes through without asking, for one project session only. Plan and manual are left as
        they are. Returns whether the value changed; the caller then calls `save_reset_assistant_mode`.

        In memory only (what `get` returns, so the dock shows Manual) and without waiting for a write on
        its way: a project switch calls it under the core's lock, before it tells clients to read.
        """
        with self._lock:
            if self._settings.values.get(ASSISTANT_MODE_KEY) not in _SESSION_ONLY_MODES:
                return False
            values = {**self._settings.values, ASSISTANT_MODE_KEY: "manual"}
            self._settings = self._settings.model_copy(update={"values": values})
            return True

    def save_reset_assistant_mode(self) -> None:
        """Write settings.json after `reset_session_assistant_mode`.

        The values of now are written, so a mode the user chose since is never overwritten. Fails closed:
        the OSError is raised for the caller to report, and the value in memory stays reset.
        """
        with self._write_turn():
            self._file_first()
            with self._lock:
                settings = self._settings
            self._save(settings)
            self._in_step = True

    def keep_assistant_mode(self, mode: str | None) -> None:
        """Store a Manual or Plan assistant mode, or clear it, that is already in force.

        None clears it, which reads as manual. The value changes in memory first (what `get` returns), then
        settings.json is written. When the file cannot be written the OSError is raised for the caller to
        report, and the value stays changed in memory, so a downgrade is never undone by a full disk, nor
        by a file that could not be read until later.
        """
        with self._write_turn():
            with self._lock:
                values = {k: v for k, v in self._settings.values.items() if k != ASSISTANT_MODE_KEY}
                if mode is not None:
                    values[ASSISTANT_MODE_KEY] = mode
                self._settings = self._settings.model_copy(update={"values": values})
                self._chosen_mode = mode
            self._file_first()
            with self._lock:
                changed = self._settings
            self._save(changed)
            self._in_step = True

    def delete_value(self, key: str) -> None:
        """Forget one UI value, so it reads as its default again."""
        _check_key(key)

        def change(s: AppSettings) -> AppSettings:
            return s.model_copy(update={"values": {k: v for k, v in s.values.items() if k != key}})

        self._change(change)


def _with_stored_views(sent: JsonValue, stored: JsonValue) -> JsonValue:
    """`sent` project views first, then the `stored` ones of other folders, as many as are kept."""
    if not isinstance(sent, dict) or not isinstance(stored, dict):
        return sent
    others = [(folder, view) for folder, view in stored.items() if folder not in sent]
    return dict([*sent.items(), *others][:MAX_PROJECT_VIEWS])


def _check_key(key: str) -> None:
    ok_chars = key.isascii() and all(c.isalnum() or c in "._-" for c in key)
    if not key or len(key) > MAX_KEY_LENGTH or not ok_chars:
        raise SettingsError(f"invalid settings key {key!r}: use 1-{MAX_KEY_LENGTH} of A-Z a-z 0-9 . _ -")
