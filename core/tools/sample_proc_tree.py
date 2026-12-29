"""Sample memory and foreground focus of an Electron + core process tree.

Writes one JSON object per line to `--out` every `--interval` seconds:
  ts         epoch milliseconds
  ws         total working set / RSS across the process tree (bytes)
  private    total private bytes (or VMS fallback) across the process tree (bytes)
  procs      number of sampled processes
  by_kind    mapping of process kind -> [ws_bytes, private_bytes]
  took_focus whether any process in the tree owns the Windows foreground window

Stops cleanly on stdin EOF, SIGTERM, or SIGINT and flushes the output file.

Usage:
  uv run --native-tls --with psutil python core/tools/sample_proc_tree.py --pid 1234 --out samples.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any

import psutil

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD


_PYTHON_RE = re.compile(r"^python\d*(?:\.\d+)*$")


def _normalize_name(raw_name: str) -> str:
    stripped = raw_name[:-4] if raw_name.lower().endswith(".exe") else raw_name
    low = stripped.lower()
    if low == "electron" or low.startswith("electron helper"):
        return "electron"
    if _PYTHON_RE.match(low):
        return "python"
    return stripped


def classify_process(proc: psutil.Process, root_pid: int, cache: dict[int, str]) -> str:
    """Return process kind: electron, electron:<type>, python, or <name>."""
    cached = cache.get(proc.pid)
    if cached is not None:
        return cached
    try:
        base = "electron" if proc.pid == root_pid else _normalize_name(proc.name())
        if base == "electron":
            cmdline = proc.cmdline()
            proc_type = next((a.split("=", 1)[1] for a in cmdline if a.startswith("--type=")), None)
            if proc_type == "utility":
                sub = next(
                    (a.split("=", 1)[1] for a in cmdline if a.startswith("--utility-sub-type=")),
                    "",
                )
                suffix = sub.rsplit(".", 1)[-1]
                proc_type = f"utility({suffix})"
            kind = f"electron:{proc_type}" if proc_type else "electron"
        else:
            kind = base
        cache[proc.pid] = kind
        return kind
    except psutil.Error:
        return "?"


def process_tree(root: psutil.Process) -> list[psutil.Process]:
    """Return `root` and all of its recursive child processes."""
    try:
        return [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return []


def foreground_pid() -> int:
    """Return the PID owning the Windows foreground window, or 0 elsewhere."""
    if os.name != "nt":
        return 0
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return 0
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def take_sample(root: psutil.Process, cache: dict[int, str]) -> dict[str, Any] | None:
    """Collect one memory and focus sample for the process tree."""
    procs = process_tree(root)
    if not procs:
        return None
    pids = {p.pid for p in procs}
    ws = 0
    private = 0
    count = 0
    by_kind: dict[str, list[int]] = {}
    for proc in procs:
        try:
            mi = proc.memory_info()
            priv = int(getattr(mi, "private", mi.vms))
            rss = int(mi.rss)
            kind = classify_process(proc, root.pid, cache)
            ws += rss
            private += priv
            count += 1
            bucket = by_kind.setdefault(kind, [0, 0])
            bucket[0] += rss
            bucket[1] += priv
        except psutil.Error:
            continue
    if count == 0:
        return None
    took_focus = os.name == "nt" and foreground_pid() in pids
    return {
        "ts": round(time.time() * 1000),
        "ws": ws,
        "private": private,
        "procs": count,
        "by_kind": by_kind,
        "took_focus": took_focus,
    }


def _watch_stdin(stop_event: threading.Event) -> None:
    """Set `stop_event` as soon as stdin closes (EOF)."""
    try:
        stream = sys.stdin.buffer
        while not stop_event.is_set():
            chunk = stream.read(1)
            if chunk == b"":
                break
    except OSError:
        pass
    finally:
        stop_event.set()


def run(pid: int, interval: float, out_path: Path) -> int:
    """Sample `pid`'s process tree until stdin EOF or termination signal."""
    try:
        root = psutil.Process(pid)
    except psutil.Error as exc:
        print(f"sample_proc_tree: cannot attach to pid {pid}: {exc}", file=sys.stderr)
        return 1

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    stdin_thread = threading.Thread(target=_watch_stdin, args=(stop_event,), daemon=True)
    stdin_thread.start()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    cache: dict[int, str] = {}
    fh: IO[str]
    with out_path.open("w", encoding="utf-8", buffering=1, newline="\n") as fh:
        while not stop_event.is_set():
            record = take_sample(root, cache)
            if record is not None:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")
                fh.flush()
            stop_event.wait(interval)
        fh.flush()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Sample memory and focus of a process tree.")
    parser.add_argument("--pid", type=int, required=True, help="Root Electron PID to track.")
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="Sampling interval in seconds (default: 0.5).",
    )
    parser.add_argument("--out", type=Path, required=True, help="Output JSONL path.")
    args = parser.parse_args()
    if args.pid <= 0:
        parser.error("--pid must be a positive integer")
    if args.interval <= 0:
        parser.error("--interval must be positive")
    raise SystemExit(run(args.pid, args.interval, args.out))


if __name__ == "__main__":
    main()
