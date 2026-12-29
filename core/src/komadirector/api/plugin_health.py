"""Cached health of plugins that do not report their own availability.

Process and remote plugins (and a few in-process ones) carry an `unavailable_reason` attribute that the
plugin list shows directly. Every other in-process plugin only answers `health()`, so without this cache
it would always look ready: a missing API key or a stopped server was found only when a job failed.

The plugin list starts a check for every such plugin whose answer is missing or old, waits a short time
for them (side by side), and shows a failed check as `unavailableReason`. A check that takes longer (a
render runtime starting) goes on in the background; when its answer changes what the list showed, the
`on_change` callback announces it so the UI reads the list again. A connection change or a failed job
makes the answers old, so the next list checks again.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from .. import plugins as pl

log = logging.getLogger(__name__)

DEFAULT_TTL_SEC = 30.0
"""How long one answer is kept: a server started or stopped outside the app shows up within this time."""

DEFAULT_WAIT_SEC = 3.0
"""How long a plugin list waits for checks; a slower check answers through `on_change`."""

_MISSING = object()


def own_unavailable_reason(plugin: object) -> object:
    """The plugin's own `unavailable_reason`, or `_MISSING` when it does not report one."""
    return getattr(plugin, "unavailable_reason", _MISSING)


def health_of(plugin: pl.Plugin) -> pl.Health:
    """`plugin.health()`; a check that raises is an error, never an API failure."""
    try:
        return plugin.health()
    except Exception as e:
        return pl.Health(status=pl.HealthStatus.ERROR, message=f"{type(e).__name__}: {e}")


def reason_of(health: pl.Health) -> str | None:
    """None for a passing check, else why the plugin cannot run (never empty)."""
    if health.status is pl.HealthStatus.OK:
        return None
    return health.message.strip() or f"health check: {health.status.value}"


@dataclass(frozen=True)
class _Entry:
    plugin: object
    checked_at: float
    reason: str | None


@dataclass
class _Pending:
    plugin: pl.Plugin
    generation: tuple[int, int]
    done: threading.Event = field(default_factory=threading.Event)


class PluginHealthCache:
    def __init__(
        self,
        *,
        ttl_sec: float = DEFAULT_TTL_SEC,
        wait_sec: float = DEFAULT_WAIT_SEC,
        clock: Callable[[], float] = time.monotonic,
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        self._ttl_sec = ttl_sec
        self._wait_sec = wait_sec
        self._clock = clock
        self.on_change = on_change
        """Called (from the checking thread) with a plugin id whose shown reason changed."""
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._entries: dict[str, _Entry] = {}
        self._pending: dict[str, _Pending] = {}
        self._generation = 0
        """Grows with every `forget` of all answers: a check that started before does not keep its answer."""
        self._forgotten: dict[str, int] = {}
        """The same for one plugin, by id: forgetting it keeps the running checks of the others."""
        self._closed = False

    def _generation_of(self, plugin_id: str) -> tuple[int, int]:
        """What a check of this plugin starts under; a `forget` that covers it changes it. Hold the lock."""
        return self._generation, self._forgotten.get(plugin_id, 0)

    def _shown(self, plugin: object, plugin_id: str) -> str | None:
        """What the list shows now: the last answer for this plugin object, even an old one."""
        entry = self._entries.get(plugin_id)
        return entry.reason if entry is not None and entry.plugin is plugin else None

    def _is_fresh(self, plugin: pl.Plugin) -> bool:
        with self._lock:
            entry = self._entries.get(plugin.id)
        # A project plugin replaced under the same id is a different object: check it again.
        if entry is None or entry.plugin is not plugin:
            return False
        return self._clock() - entry.checked_at < self._ttl_sec

    def _record(self, plugin: pl.Plugin, health: pl.Health, generation: tuple[int, int]) -> None:
        reason = reason_of(health)
        with self._lock:
            if self._closed or generation != self._generation_of(plugin.id):
                log.debug("plugin %s: the answer of an outdated health check was dropped", plugin.id)
                return
            changed = reason != self._shown(plugin, plugin.id)
            self._entries[plugin.id] = _Entry(plugin, self._clock(), reason)
        if changed:
            if reason is None:
                log.info("plugin %s is available", plugin.id)
            else:
                log.warning("plugin %s is unavailable (%s)", plugin.id, health.status.value)
                log.warning("plugin %s reason: %s", plugin.id, reason, extra={"raw": True})
        if changed and self.on_change is not None:
            self.on_change(plugin.id)

    def _run(self, pending: _Pending) -> None:
        plugin = pending.plugin
        try:
            self._record(plugin, health_of(plugin), pending.generation)
        finally:
            with self._changed:
                if self._pending.get(plugin.id) is pending:
                    del self._pending[plugin.id]
                pending.done.set()
                self._changed.notify_all()

    def _start(self, plugin: pl.Plugin) -> _Pending | None:
        """The running check of this plugin, a new one in its own thread, or None once closed."""
        with self._lock:
            if self._closed:
                return None
            pending = self._pending.get(plugin.id)
            generation = self._generation_of(plugin.id)
            if pending is not None and pending.plugin is plugin and pending.generation == generation:
                return pending
            pending = _Pending(plugin, generation)
            self._pending[plugin.id] = pending
        # A daemon thread: a check that hangs (until its own timeout) never holds up the core's exit.
        threading.Thread(target=self._run, args=(pending,), name=f"health {plugin.id}", daemon=True).start()
        return pending

    def check(self, plugin: pl.Plugin) -> pl.Health:
        """Run the plugin's health check now and keep the answer (the health route)."""
        with self._lock:
            generation = self._generation_of(plugin.id)
        health = health_of(plugin)
        if own_unavailable_reason(plugin) is _MISSING:
            self._record(plugin, health, generation)
        return health

    def warm(self, plugins: Iterable[pl.Plugin], wait_sec: float | None = None) -> None:
        """Start a check of every plugin that needs one, and wait a short time for all of them."""
        started: list[_Pending] = []
        for p in plugins:
            if own_unavailable_reason(p) is _MISSING and not self._is_fresh(p):
                pending = self._start(p)
                if pending is not None:
                    started.append(pending)
        if not started:
            return
        deadline = time.monotonic() + (self._wait_sec if wait_sec is None else wait_sec)
        with self._changed:
            while not self._closed and any(not pending.done.is_set() for pending in started):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._changed.wait(remaining)

    def close(self) -> None:
        """Stop waiting for plugin health checks and start no new ones (core shutdown).

        Any `warm` call currently waiting wakes immediately so in-flight plugin list requests do
        not delay server shutdown; background check threads are daemons and answers they produce
        after close are ignored.
        """
        with self._changed:
            if self._closed:
                return
            self._closed = True
            pending = len(self._pending)
            self._pending.clear()
            self._changed.notify_all()
        log.info("plugin health cache closed (%d pending check(s))", pending)

    def shown_reason(self, plugin: pl.Plugin) -> str | None:
        """The plugin's own reason if it reports one, else its last health check's (null while unknown).

        Checks nothing: call `warm` first.
        """
        own = own_unavailable_reason(plugin)
        if own is not _MISSING:
            return own if isinstance(own, str) or own is None else str(own)
        with self._lock:
            return self._shown(plugin, plugin.id)

    def unavailable_reason(self, plugin: pl.Plugin) -> str | None:
        """`shown_reason` after checking the plugin if its answer is missing or old."""
        self.warm([plugin])
        return self.shown_reason(plugin)

    def forget(self, plugin_id: str | None = None) -> None:
        """Make one plugin's answer old, or every answer (a connection value or secret changed).

        A check still running for a forgotten plugin does not keep its answer.

        The old answer is still shown until the new check answers, so a list read meanwhile does not
        flash a plugin as ready.
        """
        with self._lock:
            if plugin_id is None:
                self._generation += 1
            else:
                self._forgotten[plugin_id] = self._forgotten.get(plugin_id, 0) + 1
            ids = list(self._entries) if plugin_id is None else [plugin_id]
            for i in ids:
                if i in self._entries:
                    self._entries[i] = replace(self._entries[i], checked_at=float("-inf"))
            if plugin_id is None:
                self._pending.clear()
            else:
                self._pending.pop(plugin_id, None)
