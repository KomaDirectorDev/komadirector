"""Application logging: one setup for the core, a central redactor, context ids, diagnostic mode.

Every module gets its logger with `logging.getLogger(__name__)`; `setup_logging()` (called once by
`serve`) sends every record to

- a log file for this core's lifetime, `core-<time>-<pid>.log` in the app log folder, capped in
  bytes with one rotated copy; the newest `KEEP_LIFETIMES` lifetimes are kept. A file per lifetime
  means two cores (a lingering one and its replacement) never write or rotate the same file. The
  file is opened for each record and closed again, so nothing holds it between lines.
- stderr, WARNING and above only (everything when no file can be written), through a bounded
  queue and a writer thread: a parent that never reads the pipe blocks only that thread, and
  records beyond the queue are dropped and counted.

The log folder is `KOMADIRECTOR_LOG_DIR` (the desktop shell sets it to its own log folder), else
`<config_dir()>/logs`. The level is `KOMADIRECTOR_LOG_LEVEL`, else the app setting `logging.level`,
else INFO.

**Default logs hold structured data only.** Outside diagnostic mode the handlers admit only the
core's own records (loggers `komadirector` and `komadirector.*`) that are not marked raw: lifecycle
events, failure categories (exception type names), HTTP status codes and ids. Everything else is
dropped: records marked `extra={"raw": True}` (child stderr through `log_child_line`, agent output,
remote bodies, validation messages), every other library's or plugin's logger (httpx, httpcore,
uvicorn, `py.warnings`, in-process plugins). An exception passed as a `%s` argument is written as
its type name, and a traceback as its frames' file names, line numbers and functions, without
paths, source lines or the message. **Diagnostic mode** (`KOMADIRECTOR_LOG_DIAGNOSTIC=1`, else the
app setting `logging.diagnostic`) admits everything, still redacted.

Every record, in both modes, is formatted by `RedactingFormatter`: the whole line (arguments and
traceback included) goes through `redact()` first, then control characters are escaped so one
record is one physical line, then it is capped at `MAX_RECORD_CHARS`. Handler failures never print
the record (`_SafeErrors`), and never block: their fixed notice goes through the same bounded
stderr queue as ordinary stderr lines. The redaction rules are mirrored in `app/shell-electron/src/redact.ts`
and tested with the same cases (`core/tests/fixtures/redaction-cases.json`); see docs/logging.md.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import contextvars
import glob
import json
import logging
import os
import queue
import re
import sys
import sysconfig
import threading
import time
import traceback
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, MutableSequence
from datetime import datetime
from pathlib import Path
from types import CodeType, ModuleType, TracebackType
from typing import Literal
from urllib.parse import quote, quote_plus

LOG_DIR_ENV = "KOMADIRECTOR_LOG_DIR"
LOG_LEVEL_ENV = "KOMADIRECTOR_LOG_LEVEL"
DIAGNOSTIC_ENV = "KOMADIRECTOR_LOG_DIAGNOSTIC"
LEVEL_SETTING = "logging.level"
"""App setting (settings.json `values`) with the level, used when `KOMADIRECTOR_LOG_LEVEL` is unset."""
DIAGNOSTIC_SETTING = "logging.diagnostic"
"""App setting: true turns on diagnostic mode (raw outside text in the logs), when the env var is unset."""
LOG_PREFIX = "core-"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 1
KEEP_LIFETIMES = 10
MAX_RECORD_CHARS = 16_000
"""A formatted record longer than this (after redaction) is cut, marked `… (truncated)`."""
MAX_CHILD_LINE_CHARS = 16_000
"""A child's stderr line longer than this is not logged at all, only its length."""
STDERR_QUEUE = 500
REDACTED = "[REDACTED]"
SHORT_SECRET_CHARS = 4
"""Registered values shorter than this are replaced only as a whole token (not inside other words)."""
SECRET_LINE_CHARS = SHORT_SECRET_CHARS
"""Each line of a multi-line registered value this long or longer is registered on its own (
as short as a short secret, so a credential split over lines of 4+ characters is covered)."""
BASE64_MIN_CHARS = 8
"""Forms this long or longer are also registered base64-encoded (shorter ones would match by chance)."""
MANIFEST_VALUE_CHARS = 8
"""Legacy rule for a manifest without `secretEnv`: every `env` value this long or longer is registered."""

_KEYWORDS = (
    r"(?:api[_-]?key|apikey|token|secret|passw(?:or)?d|pwd|credential|private[_-]?key"
    r"|access[_-]?key|client[_-]?secret|session[_-]?key|cookie)"
)
SECRET_NAME = re.compile(r"(?i)" + _KEYWORDS)
"""An environment variable or field name whose value is treated as a secret."""

# A value after a secret name: a quoted string (to its closing quote, escapes honoured; an
# unterminated quote runs to the end of the line), a string in escaped quotes (`\"…\"`, JSON inside
# JSON) or an unquoted run. Linear: the alternatives of each repeat start with different characters.
_QUOTED = r"\"(?:[^\"\\\r\n]|\\.)*\"?|'(?:[^'\\\r\n]|\\.)*'?"
_ESCAPED_QUOTED = r"\\[\"'](?:[^\\\r\n]|\\(?![\"']))*(?:\\[\"'])?"
_VALUE = r"(?:" + _QUOTED + "|" + _ESCAPED_QUOTED + r"|(?!\[REDACTED\])[^\s\"'&,;}\]]+)"
# A name token: starts where no name character precedes it (so each token is tried once) and holds
# a secret keyword anywhere (any length: the lookahead and the run scan the token once each).
_NAME = r"(?<![\w.-])(?=[\w.-]*?" + _KEYWORDS + r")[\w.-]+"
# Between a name and its value: an optional (escaped) closing quote, then `:` or `=`.
_SEP = r"(?:\\?[\"'])?[ \t]*[:=][ \t]*"
_HEADER_NAMES = r"((?:proxy-)?authorization|set-cookie|cookie|x-api-key|api-key)"
# Between a header name and its value: as `_SEP`, or `,` before a quote (`('authorization', '…')`).
_HEADER_SEP = r"((?:\\?[\"'])?[ \t]*(?:[:=]|,(?=[ \t]*b?\\?[\"']))[ \t]*)"
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Credential headers: the whole value (quoted, or to the end of the line), whatever its scheme,
    # with folded continuation lines (a line break followed by a space or tab).
    (
        re.compile(
            r"(?i)(?<![\w-])" + _HEADER_NAMES + _HEADER_SEP + r"(?:" + _QUOTED + r"|[^\r\n]*)"
            r"(?:\r?\n[ \t][^\r\n]*)*"
        ),
        r"\1\2" + REDACTED,
    ),
    # A bearer or basic credential anywhere.
    (re.compile(r"(?i)\b(bearer|basic)([ \t]+)[A-Za-z0-9._~+/=-]{6,}"), r"\1\2" + REDACTED),
    # Everything between scheme:// and @ in a URL (user names too).
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,30}://)[^/\s@?#]{1,512}@"), r"\1" + REDACTED + "@"),
    # An authority longer than any host name (user info past the bound above): all of it.
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,30}://)[^/\s@?#]{513,}"), r"\1" + REDACTED),
    # name=value, name: value, "name": "value", \"name\": \"value\" when the name looks like a secret.
    (re.compile(r"(?i)(" + _NAME + r")(" + _SEP + r")" + _VALUE), r"\1\2" + REDACTED),
    # A command-line flag whose name looks like a secret: --api-key VALUE, -token "VALUE". The start
    # boundary excludes the same characters the name consumes, so a hyphen inside a token (`a.-b`)
    # never starts a new match: each token is scanned once (linear).
    (
        re.compile(r"(?i)(?<![\w.-])(--?(?=[\w.-]*?" + _KEYWORDS + r")[\w.-]+)([ \t]+)" + _VALUE),
        r"\1\2" + REDACTED,
    ),
    # Query parameters some services take their key or signature in.
    (re.compile(r"(?i)([?&](?:key|sig|signature)=)[^&\s\"'#]+"), r"\1" + REDACTED),
    # Common API key and token shapes, whatever surrounds them.
    (
        re.compile(
            r"\b(?:AIza[0-9A-Za-z_-]{30,}"
            r"|sk-[A-Za-z0-9_-]{16,}"
            r"|gh[pousr]_[A-Za-z0-9]{30,}"
            r"|github_pat_[A-Za-z0-9_]{20,}"
            r"|xox[abprs]-[A-Za-z0-9-]{10,}"
            r"|hf_[A-Za-z0-9]{30,}"
            r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
        ),
        REDACTED,
    ),
)

_secrets_lock = threading.Lock()
_secrets: frozenset[str] = frozenset()
"""Every form of every registered value, permanent and scoped: what `_secret_re` replaces."""
_permanent: frozenset[str] = frozenset()
"""Forms registered for the whole process (`register_secret` without a scope)."""
_scoped: dict[str, frozenset[str]] = {}
"""Forms registered for a scope, dropped by `release_secrets(scope)` unless also permanent or in
another scope (a process plugin's manifest credentials, for the plugin's lifetime)."""
_secret_re: re.Pattern[str] | None = None


_PERCENT = re.compile(r"%[0-9A-F]{2}")
LINE_BREAK = re.compile(r"\r\n|\r|\n")
"""CR, LF and CRLF: the line boundaries of child output as it is read. A multi-line value's
components are registered at these and at `str.splitlines` boundaries (U+2028, U+2029, NEL, VT,
FF, FS, GS, RS as well), so each piece is known wherever a printer cut it."""


def _variants(value: str) -> set[str]:
    """The value and the forms it takes in logs.

    The value, the value without trailing white space, and each line of 4+ characters of a
    multi-line value, split both at CR/LF (`LINE_BREAK`, as child output is read) and at every
    `str.splitlines` boundary, stripped; each of those URL-encoded (`%20`
    and `+`, upper- and lower-case escapes), JSON-escaped (ASCII and not), as the inside of a Python
    `str` and UTF-8 `bytes` repr, and (8+ characters) base64-encoded as a whole, standard and
    URL-safe, with and without padding. Not covered (docs/logging.md): other escapings, base64 that
    starts elsewhere than the value, and a single-line value split over lines by whatever prints it.
    """
    forms = {value, value.rstrip()}
    lines = {*LINE_BREAK.split(value), *value.splitlines()}
    if len(lines) > 1:
        forms.update(line.strip() for line in lines if len(line.strip()) >= SECRET_LINE_CHARS)
    out: set[str] = set()
    for form in forms:
        if not form:
            continue
        encoded = (quote(form, safe=""), quote_plus(form, safe=""))
        out.update(encoded)
        out.update(_PERCENT.sub(lambda m: m.group().lower(), e) for e in encoded)
        out.update(
            {
                form,
                json.dumps(form)[1:-1],
                json.dumps(form, ensure_ascii=False)[1:-1],
                repr(form)[1:-1],
                repr(form.encode("utf-8"))[2:-1],
            }
        )
        if len(form) >= BASE64_MIN_CHARS:
            raw = form.encode("utf-8")
            for b64 in (base64.b64encode(raw).decode("ascii"), base64.urlsafe_b64encode(raw).decode("ascii")):
                out.update({b64, b64.rstrip("=")})
    return out


def _rebuild() -> None:
    """Recompiles `_secret_re` from `_permanent` and `_scoped`. Call with `_secrets_lock` held."""
    global _secrets, _secret_re
    _secrets = _permanent.union(*_scoped.values())
    long = sorted((s for s in _secrets if len(s) >= SHORT_SECRET_CHARS), key=len, reverse=True)
    short = sorted((s for s in _secrets if len(s) < SHORT_SECRET_CHARS), key=len, reverse=True)
    # Longest first, so a secret that contains another is replaced whole; short ones only as a token.
    parts = [re.escape(s) for s in long]
    if short:
        parts.append(r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(s) for s in short) + r")(?![A-Za-z0-9])")
    _secret_re = re.compile("|".join(parts)) if parts else None


def register_secret(value: str | None, *, scope: str | None = None) -> None:
    """Never log `value` (nor the forms `_variants` lists). Safe to call from any thread.

    Without `scope` the value is replaced for the rest of the process. With `scope` it is replaced
    until `release_secrets(scope)`: a process plugin's manifest credentials live as long as
    the plugin, not as long as the core.
    """
    global _permanent
    if not value:
        return
    with _secrets_lock:
        forms = frozenset(_variants(value))
        if scope is None:
            if forms <= _permanent:
                return
            _permanent = _permanent | forms
        else:
            held = _scoped.get(scope, frozenset())
            if forms <= held:
                return
            _scoped[scope] = held | forms
        if not forms <= _secrets:
            _rebuild()


def release_secrets(scope: str) -> None:
    """Stops replacing the values registered under `scope`.

    Forms that are also registered permanently or under another scope stay. Call it once nothing
    that could print them still runs.
    """
    with _secrets_lock:
        if _scoped.pop(scope, None) is not None:
            _rebuild()


def register_env_secrets(env: Mapping[str, str], names: tuple[str, ...] = ()) -> None:
    """Registers the values of `names` and of every variable whose name looks like a secret."""
    wanted = {n.upper() for n in names}
    for name, value in env.items():
        if name.upper() in wanted or SECRET_NAME.search(name):
            register_secret(value)


def register_manifest_env(
    env: Mapping[str, str],
    secret_env: Iterable[str] | None,
    *,
    available: Mapping[str, str],
    scope: str,
    case_insensitive: bool = False,
) -> int:
    """Registers a process plugin's manifest credentials under `scope`.

    - A manifest **with** `secretEnv` (`secret_env` is a list, possibly empty): the value of each
      listed name and of each `env` name that looks like a secret (`SECRET_NAME`), as the child sees
      it (`available`, its launch environment, so an inherited name counts). Any length: under 4
      characters a value is replaced only as a whole token. Other `env` values are ordinary and are
      not registered. A listed name that resolves to no value is registered itself, in case a value
      was pasted where a name belongs; not a name the app itself knows (`SECRET_ENV`), so a message
      can still say which key is not set.
    - A manifest **without** `secretEnv` (`secret_env` is None) keeps the earlier rule for
      compatibility: secret-shaped names as above, and every `env` value of `MANIFEST_VALUE_CHARS`
      or more characters, as the manifest gives it. So does one that lists only names the app itself
      knows: they are there to let the plugin have them and say nothing about the other values.

    `case_insensitive` (Windows, where environment names ignore case) matches names without case.
    Returns how many values were registered (never the values or the names).
    """

    def key(name: str) -> str:
        return name.upper() if case_insensitive else name

    launch = {key(k): v for k, v in available.items()}
    declared = list(dict.fromkeys(secret_env)) if secret_env is not None else []
    names = {key(n): n for n in [*declared, *(n for n in env if SECRET_NAME.search(n))]}
    listed = {key(n) for n in declared if n.upper() not in _secret_env_names()}
    count = 0
    for folded in names:
        value = launch.get(folded)
        if value:
            register_secret(value, scope=scope)
            count += 1
        elif folded in listed:
            register_secret(names[folded], scope=scope)
    if secret_env is None or (declared and not listed):
        for value in env.values():
            if len(value) >= MANIFEST_VALUE_CHARS:
                register_secret(value, scope=scope)
                count += 1
    return count


def redact(text: str) -> str:
    """`text` without registered secrets or anything that looks like a credential."""
    pattern = _secret_re
    if pattern is not None:
        text = pattern.sub(REDACTED, text)
    for rule, replacement in _PATTERNS:
        text = rule.sub(replacement, text)
    return text


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_NAMED = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def one_line(text: str) -> str:
    """Control characters and line separators escaped (`\\n`, `\\x1b`, `\\u2028`): one physical line."""
    return _CONTROL.sub(
        lambda m: _NAMED.get(
            m.group(), f"\\x{ord(m.group()):02x}" if ord(m.group()) < 0x100 else f"\\u{ord(m.group()):04x}"
        ),
        text,
    )


def cap(text: str, limit: int = MAX_RECORD_CHARS) -> str:
    """`text` cut to `limit` characters, marked. Call only on text that is already redacted."""
    return text if len(text) <= limit else text[:limit] + "… (truncated)"


OUTSIDE_MAX_CHARS = 80
"""How many characters of a value from outside the core `outside` keeps."""


def outside(value: object, limit: int = OUTSIDE_MAX_CHARS) -> str:
    """A value from outside the core (a store's answer, a pack's content), safe to show in a message.

    It is redacted whole, quoted and escaped as Python writes it (no control characters, line breaks or
    direction marks; printable text of any language stays readable), then cut to `limit` characters.
    A log line still carries such a value at debug level only, unless it names what the request is about.
    """
    text = repr(redact(value)) if isinstance(value, str) else redact(repr(value))
    return text if len(text) <= limit else text[: limit - 3] + "..."


# -------------------------------------------------------------------------------- diagnostic mode

_TRUE = {"1", "true", "yes", "on"}
_diagnostic = False
DiagnosticSource = Literal["environment", "setting", "default"]
_diagnostic_source: DiagnosticSource = "default"
_mode_lock = threading.RLock()


def diagnostic() -> bool:
    """Whether diagnostic mode is on: raw outside text (child output, remote bodies) is logged."""
    return _diagnostic


def diagnostic_state() -> tuple[bool, DiagnosticSource]:
    """Return the effective diagnostic mode and its source.

    The environment override (KOMADIRECTOR_LOG_DIAGNOSTIC) takes precedence over the
    logging.diagnostic setting. The default is off.
    """
    with _mode_lock:
        return _diagnostic, _diagnostic_source


def apply_diagnostic_setting(value: object) -> bool:
    """Diagnostic mode from `KOMADIRECTOR_LOG_DIAGNOSTIC` if set, else from the app setting `value`."""
    global _diagnostic, _diagnostic_source
    with _mode_lock:
        env = os.environ.get(DIAGNOSTIC_ENV)
        source: DiagnosticSource
        if env is not None and env.strip():
            on, source = env.strip().lower() in _TRUE, "environment"
        elif isinstance(value, bool):
            on, source = value, "setting"
        else:
            on, source = False, "default"
        _diagnostic_source = source
        if on != _diagnostic:
            _diagnostic = on
            log = logging.getLogger(__name__)
            if on:
                log.warning(
                    "diagnostic mode on (%s): logs may contain private data or credentials"
                    " from plugins and agents",
                    source,
                )
            else:
                log.info("diagnostic mode off (%s)", source)
        return on


@contextlib.contextmanager
def diagnostic_lock() -> Iterator[None]:
    """Holds the lock that `change_diagnostic_setting` stores and applies under: read the stored
    `logging.diagnostic` setting and `diagnostic_state()` inside it to get a coherent pair."""
    with _mode_lock:
        yield


def change_diagnostic_setting(store: Callable[[], None], value: object) -> bool:
    """Stores the `logging.diagnostic` setting with `store()` and applies `value`, as one step: two
    changes at once can never leave the stored setting (which the shell reads) and the core's mode
    apart. Returns the effective mode."""
    with _mode_lock:
        store()
        return apply_diagnostic_setting(value)


def describe_error(error: BaseException) -> str:
    """The error's type name: the category for a default record. Its message goes in a separate raw
    record (`log_error_detail`), so the filter decides when the record is written, not the caller."""
    return type(error).__name__


def describe_os_error(error: OSError, *, kind: str | None = None) -> str:
    """Error type, optional `kind`, and numeric `errno`/`winerror` for a default log record.

    Args:
        error: The `OSError` to describe.
        kind: Optional fixed failure category (e.g. ``size_changed``, ``short_write``, ``disk_full``,
            ``other``).

    Returns:
        A structured description with no paths, file names, `strerror`, or exception message text.
    """
    name = next(
        (
            cls.__name__
            for cls in type(error).__mro__
            if issubclass(cls, OSError) and not cls.__name__.startswith("_")
        ),
        "OSError",
    )
    parts = [name]
    if kind:
        parts.append(f"kind={kind}")
    if isinstance(error.errno, int) and not isinstance(error.errno, bool):
        parts.append(f"errno={error.errno}")
    winerror = getattr(error, "winerror", None)
    if isinstance(winerror, int) and not isinstance(winerror, bool):
        parts.append(f"winerror={winerror}")
    return ", ".join(parts)


def log_error_detail(logger: logging.Logger, error: BaseException, level: int = logging.WARNING) -> None:
    """Logs the error's message as a raw record (written only in diagnostic mode; nothing when the
    message is empty). Pair it with a default record that carries `describe_error(error)`."""
    if str(error):
        logger.log(level, "%s: %s", type(error).__name__, str(error), extra={"raw": True})


MAX_FAILURE_ERRORS = 8
"""How many errors `describe_failure` names: causes and members of groups count."""


def _trusted_module(name: object) -> ModuleType | None:
    """The imported module `name` if it is a file of the core, or of Python or an installed package."""
    module = sys.modules.get(name) if isinstance(name, str) else None
    if module is None or not isinstance(name, str):
        return None
    top, *inner = name.split(".")
    if top in sys.stdlib_module_names:
        return module
    file = Path(getattr(module, "__file__", None) or "")
    if top == __name__.partition(".")[0]:
        stem = file.parent if file.stem == "__init__" else file.with_suffix("")
        return module if stem == Path(__file__).parent.joinpath(*inner) else None
    installed = (sysconfig.get_path("purelib"), sysconfig.get_path("platlib"))
    return module if any(file.is_relative_to(folder) for folder in installed) else None


def _known_type(error: BaseException) -> str:
    """The name of the error's type, or of its nearest base that its own trusted module has by that name."""
    for cls in type(error).__mro__:
        module = _trusted_module(cls.__module__)
        name: str = cls.__name__
        if module is not None and vars(module).get(name) is cls:
            return name
    return "BaseException"


def _core_place(error: BaseException, passing: Collection[CodeType]) -> str:
    """Where in the core's own code `error` happened, `at <module>:<line>`: the innermost such frame."""
    package = __name__.partition(".")[0]
    place = "outside the core's own code"
    for frame, line in traceback.walk_tb(error.__traceback__):
        name = str(frame.f_globals.get("__name__"))
        if name.partition(".")[0] != package or frame.f_code in passing:
            continue
        module = _trusted_module(name)
        if module is not None and vars(module) is frame.f_globals:
            place = f"at {name}:{line}"
    return place


def describe_failure(error: BaseException, passing: Collection[CodeType] = ()) -> str:
    """What failed and where in the core's own code, for a default log record.

    Args:
        error: The error, with its traceback.
        passing: Code that only calls the rest of the app (a middleware), so its frames say nothing
            about where an error happened.

    Returns:
        The error's type and the module and line of its innermost frame in the core, then the same for
        its cause, or the error it was raised while handling, and for the members of a group: at most
        `MAX_FAILURE_ERRORS`, and one `...` for what is left out. A type that is not one of Python, the
        core or an installed package is named as its nearest base that is. Never a message or a path.
    """
    seen: set[int] = set()

    def describe(e: BaseException) -> str:
        if id(e) in seen or len(seen) >= MAX_FAILURE_ERRORS:
            return "..."
        seen.add(id(e))
        text = f"{_known_type(e)} {_core_place(e, passing)}"
        if isinstance(e, BaseExceptionGroup):
            members = [describe(member) for member in e.exceptions[:MAX_FAILURE_ERRORS]]
            shown = [member for member in members if member != "..."]
            left_out = ["..."] if len(shown) < len(e.exceptions) else []
            text += f" [{', '.join(shown + left_out)}]"
        cause = e.__context__ if e.__cause__ is None and not e.__suppress_context__ else e.__cause__
        return f"{text} (from {describe(cause)})" if cause is not None else text

    return describe(error)


# ---------------------------------------------------------------------------------------- context

_context: contextvars.ContextVar[tuple[tuple[str, str], ...]] = contextvars.ContextVar(
    "komadirector_log_context", default=()
)
_project: str | None = None


def set_project(name: str | None) -> None:
    """The open project (one per core), added to every line as `project=`."""
    global _project
    _project = name


@contextlib.contextmanager
def log_context(**ids: str | None) -> Iterator[None]:
    """Adds `name=value` ids (such as `job`) to every line logged in this context (thread, task)."""
    added = tuple((k, v) for k, v in ids.items() if v)
    token = _context.set(_context.get() + added)
    try:
        yield
    finally:
        _context.reset(token)


def structured(record: logging.LogRecord) -> bool:
    """Whether a record is one of the core's own structured events.

    Only these are written outside diagnostic mode: from a `komadirector` or `komadirector.*` logger
    (not a plugin's or a library's) and not marked `raw`.
    """
    name = record.name
    return (name == "komadirector" or name.startswith("komadirector.")) and not getattr(record, "raw", False)


class _ContextFilter(logging.Filter):
    """Outside diagnostic mode admits only `structured` records, with exception arguments reduced to
    their type names; fills in `source` (default `core`) and `ctx`."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not _diagnostic:
            if not structured(record):
                return False
            args = record.args
            if isinstance(args, tuple) and any(isinstance(a, BaseException) for a in args):
                record.args = tuple(type(a).__name__ if isinstance(a, BaseException) else a for a in args)
        if not getattr(record, "source", None):
            record.source = "core"
        ids = ([("project", _project)] if _project else []) + list(_context.get())
        record.ctx = (" [" + " ".join(f"{k}={v}" for k, v in ids) + "]") if ids else ""
        return True


class RedactingFormatter(logging.Formatter):
    """Formats the whole record, redacts it, escapes control characters, then caps it."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")

    def formatException(self, ei: object) -> str:
        """The whole traceback in diagnostic mode; otherwise each frame as `file.py:line` (the file
        name without folders), then the exception type: no paths, function names, source or message."""
        if _diagnostic:
            return super().formatException(ei)  # type: ignore[arg-type]
        kind: object = ei[0]  # type: ignore[index]
        tb: TracebackType | None = ei[2]  # type: ignore[index]
        frames = "".join(
            f"  {Path(frame.f_code.co_filename).name}:{line}\n" for frame, line in traceback.walk_tb(tb)
        )
        name = getattr(kind, "__name__", "Exception")
        return (
            f"Traceback (most recent call last):\n{frames}{name} (message left out; diagnostic mode is off)"
        )

    def formatStack(self, stack_info: str) -> str:
        """A stack only in diagnostic mode (it holds paths and source lines)."""
        return stack_info if _diagnostic else "(stack left out; diagnostic mode is off)"

    def format(self, record: logging.LogRecord) -> str:
        record.exc_text = None  # the mode decides what the traceback shows: never reuse a cached one
        return cap(one_line(redact(super().format(record))))


FORMAT = "%(asctime)s %(levelname)-7s %(source)s %(name)s%(ctx)s: %(message)s"

# ---------------------------------------------------------------------------------------- handlers


class _StderrWriter:
    """One bounded queue and one writer thread for everything the core writes to stderr, so a
    parent that never reads the pipe blocks only that thread. Lines beyond the queue are dropped
    (`offer` says so). The thread starts on first use and lives for the process; `drain` runs at exit.
    """

    def __init__(self, maxsize: int = STDERR_QUEUE) -> None:
        self.queue: queue.Queue[str] = queue.Queue(maxsize)
        self._started = False
        self._lock = threading.Lock()

    def offer(self, line: str) -> bool:
        """Queues `line` without waiting; False when the queue is full (the line is dropped)."""
        if not self._started:
            with self._lock:
                if not self._started:
                    threading.Thread(target=self._write, name="log-stderr", daemon=True).start()
                    self._started = True
        try:
            self.queue.put_nowait(line)
        except queue.Full:
            return False
        return True

    def room(self) -> int:
        """How many more lines fit now."""
        return self.queue.maxsize - self.queue.qsize()

    def _write(self) -> None:
        while True:
            line = self.queue.get()
            with contextlib.suppress(Exception):
                sys.stderr.write(line)
                sys.stderr.flush()
            self.queue.task_done()

    def drain(self, timeout: float = 1.0) -> None:
        """Waits up to `timeout` seconds for queued lines to be written (at exit)."""
        deadline = time.monotonic() + timeout
        while self.queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)


_stderr = _StderrWriter()
atexit.register(_stderr.drain)


class _SafeErrors:
    """A handler failure queues a fixed code and the error type for stderr, at most once a minute:
    never the record, and never waiting on the pipe."""

    _last_error = 0.0

    def handleError(self, record: logging.LogRecord) -> None:
        now = time.monotonic()
        if now - self._last_error < 60:
            return
        self._last_error = now
        kind = sys.exc_info()[0]
        _stderr.offer(f"komadirector: E_LOG_WRITE log handler failed ({getattr(kind, '__name__', '?')})\n")


class LifetimeFileHandler(_SafeErrors, logging.Handler):
    """Appends each record to `path` (opened and closed per record), capped at `max_bytes` in UTF-8.

    Over the cap the file is renamed to `path.1` (older copies shift up to `backup_count`). If the
    rename fails (another program holds the file) the file stops growing: records are dropped and
    counted, the rename is tried again at most every 5 seconds, and the count is logged once it
    succeeds. A missing folder is created again.
    """

    def __init__(self, path: Path, max_bytes: int = MAX_BYTES, backup_count: int = BACKUP_COUNT) -> None:
        super().__init__()
        self.path = path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.dropped = 0
        self._retry_at = 0.0

    def _append(self, data: bytes) -> None:
        try:
            with open(self.path, "ab") as f:
                f.write(data)
        except FileNotFoundError:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "ab") as f:
                f.write(data)

    def _rotate(self) -> bool:
        if time.monotonic() < self._retry_at:
            return False
        try:
            for i in range(self.backup_count - 1, 0, -1):
                older = self.path.with_name(f"{self.path.name}.{i}")
                if older.exists():
                    os.replace(older, self.path.with_name(f"{self.path.name}.{i + 1}"))
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
            return True
        except OSError:
            self._retry_at = time.monotonic() + 5
            return False

    def emit(self, record: logging.LogRecord) -> None:
        """Append the record to this run's log file, starting a new file when it is full."""
        try:
            data = (self.format(record) + "\n").encode("utf-8", "replace")
            try:
                size = self.path.stat().st_size
            except FileNotFoundError:
                size = 0
            dropped = self.dropped
            if dropped:  # the notice goes in the same write, and counts towards the cap
                stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
                note = (
                    f"{stamp} WARNING core komadirector.logs: {dropped} records dropped"
                    " (the file could not be rotated)\n"
                )
                data = note.encode() + data
            if size and size + len(data) > self.max_bytes and not self._rotate():
                self.dropped += 1
                return
            self._append(data)
            self.dropped -= dropped
        except Exception:
            self.handleError(record)


class QueueStderrHandler(_SafeErrors, logging.Handler):
    """Writes formatted records to stderr through a bounded queue and a writer thread (`_StderrWriter`;
    by default the process-wide one, so setting up again starts no new thread).

    A parent that never reads the pipe blocks only the writer thread; once the queue is full,
    records are dropped and counted (the count is written when there is room again).
    """

    def __init__(self, maxsize: int | None = None) -> None:
        super().__init__()
        self.writer = _stderr if maxsize is None else _StderrWriter(maxsize)
        self.dropped = 0

    def emit(self, record: logging.LogRecord) -> None:
        """Offer the record to the stderr writer without waiting; a full queue counts it as dropped."""
        try:
            line = self.format(record) + "\n"
            notice = f"komadirector: {self.dropped} stderr log records dropped\n"
            if self.dropped and self.writer.room() > 1 and self.writer.offer(notice):
                self.dropped = 0
            if not self.writer.offer(line):
                self.dropped += 1
        except Exception:
            self.handleError(record)

    def drain(self, timeout: float = 1.0) -> None:
        """Waits up to `timeout` seconds for queued lines to be written (at exit)."""
        self.writer.drain(timeout)


# ------------------------------------------------------------------------------------------ setup

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def parse_level(value: object) -> int | None:
    """A level name (any case, `warn` too) as a `logging` level, or None when it is not one."""
    return _LEVELS.get(value.strip().upper()) if isinstance(value, str) else None


def log_dir() -> Path:
    """`KOMADIRECTOR_LOG_DIR`, else `<config_dir()>/logs`."""
    override = os.environ.get(LOG_DIR_ENV)
    if override:
        return Path(override)
    from .settings import config_dir

    return config_dir() / "logs"


def lifetime_file_name(now: datetime | None = None, pid: int | None = None) -> str:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{LOG_PREFIX}{stamp}-{pid or os.getpid()}.log"


_RUN_FILE = re.compile(r"^(.+\.log)(?:\.\d+)?$")


def prune(folder: Path, prefix: str = LOG_PREFIX, keep: int = KEEP_LIFETIMES) -> None:
    """Deletes the files of all but the newest `keep` lifetimes, best effort.

    A lifetime is `<prefix><time>-<pid>.log` with its copies (`.log.1`), or copies left without
    their file. The newest is the one with the latest time in its name; lifetimes started in the
    same second are ordered by their newest file's modification time (not by their pid). A file
    that cannot be deleted is left; the rest still are.
    """
    runs: dict[str, tuple[str, float]] = {}
    with contextlib.suppress(OSError):
        for p in folder.iterdir():
            match = _RUN_FILE.match(p.name)
            if not match or not p.name.startswith(prefix):
                continue
            with contextlib.suppress(OSError):
                if not p.is_file():
                    continue
                base, mtime = match.group(1), p.stat().st_mtime
                stamp = base[len(prefix) :].rsplit("-", 1)[0]
                runs[base] = max(runs.get(base, (stamp, mtime)), (stamp, mtime))
    for base in sorted(runs, key=lambda b: runs[b], reverse=True)[keep:]:
        with contextlib.suppress(OSError):
            for p in [folder / base, *folder.glob(f"{glob.escape(base)}.*")]:
                with contextlib.suppress(OSError):
                    if p.is_file():
                        p.unlink()


_installed: list[logging.Handler] = []


def setup_logging(
    *,
    folder: Path | None = None,
    level: int | None = None,
    setting: object = None,
    diagnostic_setting: object = None,
    stderr: bool = True,
) -> Path | None:
    """Sends every record to this lifetime's log file and stderr, redacted. Safe to call again.

    The level: `level`, else `KOMADIRECTOR_LOG_LEVEL`, else `setting` (the app setting), else INFO.
    Returns the log file, or None when no file can be written in the folder (then stderr only).
    """
    register_env_secrets(os.environ, _secret_env_names())
    root = logging.getLogger()
    for handler in _installed:
        root.removeHandler(handler)
        handler.close()
    _installed.clear()
    chosen = level or parse_level(os.environ.get(LOG_LEVEL_ENV)) or parse_level(setting) or logging.INFO
    formatter = RedactingFormatter(FORMAT)
    context = _ContextFilter()
    handlers: list[logging.Handler] = []
    echo = QueueStderrHandler() if stderr else None  # the process-wide writer: drained at exit
    if echo is not None:
        handlers.append(echo)
    target = folder or log_dir()
    path: Path | None = target / lifetime_file_name()
    problem: str | None = None
    try:
        assert path is not None
        target.mkdir(parents=True, exist_ok=True)
        prune(target, keep=KEEP_LIFETIMES - 1)
        with open(path, "ab"):  # fail here, not on the first record, when the file cannot be written
            pass
        handlers.append(LifetimeFileHandler(path))
    except OSError as e:
        problem, path = f"cannot write logs in the log folder ({type(e).__name__})", None
    if echo is not None and path is not None:
        echo.setLevel(logging.WARNING)
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(context)
        root.addHandler(handler)
        _installed.append(handler)
    root.setLevel(chosen)
    apply_diagnostic_setting(diagnostic_setting)
    logging.captureWarnings(True)
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_uncaught_thread
    if problem:
        logging.getLogger(__name__).warning("%s", problem)
    return path


def child_environment() -> dict[str, str]:
    """What a child process the core starts needs to log like the core (the plugin host): the
    resolved level and the mode, `1` or `0` (always set, so a child never decides on its own).
    Apply it after any environment of the child's own: these keys are the app's."""
    return {
        LOG_LEVEL_ENV: logging.getLevelName(logging.getLogger().getEffectiveLevel()),
        DIAGNOSTIC_ENV: "1" if _diagnostic else "0",
    }


def _secret_env_names() -> tuple[str, ...]:
    from .connections import SECRET_ENV

    return SECRET_ENV


def _log_uncaught(kind: type[BaseException], value: BaseException, tb: TracebackType | None) -> None:
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, value, tb)
        return
    logging.getLogger("komadirector").critical("uncaught exception", exc_info=(kind, value, tb))


def _log_uncaught_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread else "?"
    if args.exc_value is None:
        logging.getLogger("komadirector").error("uncaught %s in thread %s", args.exc_type.__name__, name)
        return
    logging.getLogger("komadirector").error(
        "uncaught exception in thread %s", name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
    )


_CHILD_LEVEL = re.compile(r"^\s*(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\b[\s:|-]*")
# A folded or space-prefixed line, or a carriage return before white space inside one line: the
# continuation of something the line before started (a header's value), which redaction cannot see.
_CONTINUATION = re.compile(r"^[ \t]|\r[ \t]")
# Two or more backslashes before a quote: an escaped quote inside an escaped-quoted value (JSON in
# JSON in JSON). Where such a value ends is ambiguous to the redactor's grammar.
_NESTED_ESCAPE = re.compile(r"\\{2,}[\"']")
CONTINUATION_NOTE = "(a continuation line, not logged)"
NESTED_ESCAPE_NOTE = "(a line with nested escaped quotes, not logged)"


def child_line_text(line: str) -> str | None:
    """What may be kept of one stderr line of a child process (a plugin, an agent, the render
    runtime), for its log record and for a tail kept to explain a failure: None for a blank line,
    else the line without trailing white space, or a note in its place when the redactor could not
    parse it confidently.

    Left out, whatever their content (docs/logging.md): a line longer than
    `MAX_CHILD_LINE_CHARS` (`(a line of N characters, not logged)`; never cut before redaction), a
    continuation line (it starts with a space or tab, or has a carriage return before one: the
    folded value of a header on an earlier line) and a line with nested escaped quotes (two or more
    backslashes before a quote).
    """
    line = line.rstrip()
    if not line:
        return None
    if len(line) > MAX_CHILD_LINE_CHARS:
        return f"(a line of {len(line)} characters, not logged)"
    if _CONTINUATION.search(line):
        return CONTINUATION_NOTE
    if _NESTED_ESCAPE.search(line):
        return NESTED_ESCAPE_NOTE
    return line


def keep_child_line(tail: MutableSequence[str], line: str) -> str | None:
    """Appends what a tail may keep of `line` to `tail` (kept to explain a failure) and returns it.

    That is `child_line_text(line)`, then redacted. A tail becomes job-error text, which the
    API, the UI and later records carry, so it is redacted when it is kept, while the values it may
    hold are still registered (a plugin's manifest credentials are released when it closes). A note
    the tail already ends with is not repeated. None, and nothing appended, for a blank line.
    """
    text = child_line_text(line)
    if text is None:
        return None
    text = redact(text)
    if not (text.startswith("(") and tail and tail[-1] == text):
        tail.append(text)
    return text


_STRUCTURED_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]")
"""The boundaries `str.splitlines` splits at, as a pattern, so each line's offsets are known."""


def _masked(text: str, start: int, end: int, spans: list[tuple[int, int]]) -> str:
    """`text[start:end]` with each part a span in `spans` covers replaced by `REDACTED` (a span
    that runs past either end is cut at it, so a value across lines is masked in each line)."""
    out: list[str] = []
    at = start
    for s, e in spans:
        if e <= at or s >= end:
            continue
        out.append(text[at : max(s, at)])
        out.append(REDACTED)
        at = min(e, end)
    out.append(text[at:end])
    return "".join(out)


def retained_text(text: str) -> str:
    """Untrusted text a child sent, made safe to keep and show.

    Registered values are found in the original text as a whole, so one that holds a line
    separator (CRLF, U+2028, NEL, …) is found whole. The text is then split at
    `str.splitlines` boundaries, and each original line is judged by `child_line_text` as it was
    received, before any masking: a line too long, a continuation or a line
    with nested escaped quotes becomes its note whatever a registered value covers in it. Only an
    admitted line is emitted, with the parts the found values cover replaced and then redacted
    whole (`redact`, a header's value ending at the line's end). Lines are joined with newlines,
    and a note the result already ends with is not repeated.

    Use it for a child's own diagnostic fields (a process plugin's error, health, progress and
    result messages, a runtime's structured error) as they are received, while the credentials the
    child could hold are still registered.
    """
    pattern = _secret_re
    spans = [m.span() for m in pattern.finditer(text)] if pattern is not None else []
    kept: list[str] = []
    start = 0
    bounds = [(m.start(), m.end()) for m in _STRUCTURED_LINE_BREAK.finditer(text)]
    for line_end, next_start in [*bounds, (len(text), len(text))]:
        line = text[start:line_end]
        admitted = child_line_text(line)  # judged on the original line
        if admitted is not None:
            if admitted == line.rstrip():
                admitted = redact(_masked(text, start, start + len(admitted), spans))
            if not (admitted.startswith("(") and kept and kept[-1] == admitted):
                kept.append(admitted)
        start = next_start
    return "\n".join(kept)


def log_child_line(logger: logging.Logger, source: str, line: str, default: int = logging.INFO) -> None:
    """Logs one stderr line of a child process (a plugin, an agent, the render runtime) with its
    `source` tag.

    Raw: written only in diagnostic mode (the filter drops it otherwise), redacted like every
    record. What is written is `child_line_text(line)`: a line the redactor cannot parse confidently
    is replaced by a note. A line that starts with a level name keeps that level; others get `default`.
    """
    if not _diagnostic:
        return  # cheap exit: the filter would drop it anyway
    text = child_line_text(line)
    if text is None:
        return
    match = _CHILD_LEVEL.match(text)
    level = parse_level(match.group(1)) if match else None
    logger.log(level or default, "%s", text, extra={"source": source, "raw": True})


# --------------------------------------------------------------------------------- typed events

EVENTS_LOGGER = "komadirector.events"
"""The logger `log_event` writes to: one of the core's own, so its records pass the default filter."""
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_EVENT_TEXT = re.compile(r"[A-Za-z0-9_.-]{1,64}")
EventValue = int | float | bool | str | None


def _event_value(value: EventValue) -> str:
    if value is None or isinstance(value, bool | int | float):
        return str(value)
    return value if _EVENT_TEXT.fullmatch(value) else "(text)"


def log_event(level: int, event: str, /, *, source: str = "core", **fields: EventValue) -> None:
    """Log a typed runtime event that default logs keep.

    The core formats it from `event` (lower-case letters, digits and `_ . -`) and fields of numbers,
    booleans, None or short identifier-like strings (an exception type name, a state); any other string
    is written as `(text)`. Use it for a lifecycle point outside the core's own loggers, such as a
    built-in plugin's runtime start, exit or spawn failure; raw text still goes in a `raw` record.

        logs.log_event(logging.INFO, "render.runtime.exited", pid=pid, code=code)
        → INFO    core komadirector.events: render.runtime.exited pid=123 code=0
    """
    name = event if _EVENT_NAME.fullmatch(event) else "(invalid event)"
    tag = source if _EVENT_NAME.fullmatch(source) else "core"
    text = " ".join(
        [name, *(f"{k}={_event_value(v)}" for k, v in fields.items() if _EVENT_NAME.fullmatch(k))]
    )
    logging.getLogger(EVENTS_LOGGER).log(level, "%s", text, extra={"source": tag})
