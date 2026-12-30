"""Split the core and plugin pytest files into balanced, disjoint shards.

Reads `[tool.pytest.ini_options].testpaths` from `core/pyproject.toml` so newly added test files
and testpaths are included automatically without updating the workflow.
"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CORE_DIR = REPO_ROOT / "core"

# Seconds on hosted Windows (one process) of the files that take far longer than their size says. They only
# balance the shards: a file that is not listed, or a value that is out of date, never leaves a test out.
SLOW_FILE_SECONDS = {
    "tests/test_assistant.py": 700.0,
    "tests/test_queue_mutations.py": 280.0,
    "tests/test_keep_session_id.py": 275.0,
}
# What the other files take on average, for files known only by their size.
BYTES_PER_SECOND = 2100


def discover_test_files(core_dir: Path = DEFAULT_CORE_DIR) -> list[str]:
    """Return all pytest test files under `core/pyproject.toml`'s configured `testpaths`.

    Paths are returned relative to `core_dir` using POSIX `/` separators, sorted deterministically
    and deduplicated by resolved path.
    """
    pyproject_path = core_dir / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    pytest_cfg = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
    raw_testpaths = pytest_cfg.get("testpaths", ["tests"])
    if not isinstance(raw_testpaths, list) or not all(isinstance(p, str) for p in raw_testpaths):
        raise ValueError(f"Invalid tool.pytest.ini_options.testpaths in {pyproject_path}")

    core_resolved = core_dir.resolve()
    seen: set[Path] = set()
    files: list[str] = []
    for raw in raw_testpaths:
        base = (core_dir / raw).resolve()
        if not base.exists():
            raise FileNotFoundError(f"testpaths entry does not exist: {raw}")
        candidates = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for path in candidates:
            if "__pycache__" in path.parts:
                continue
            name = path.name
            if not (name.startswith("test_") or name.endswith("_test.py")):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            rel = Path(os.path.relpath(resolved, core_resolved)).as_posix()
            files.append(rel)
    return sorted(files)


def split_test_files(
    files: Sequence[str],
    total: int,
    *,
    core_dir: Path = DEFAULT_CORE_DIR,
) -> list[list[str]]:
    """Partition `files` into `total` disjoint shards balanced by expected time (LPT bin-packing).

    The expected time is `SLOW_FILE_SECONDS`, or else follows from the file's size.
    Every input file appears in exactly one shard. Within each shard, paths are sorted
    lexicographically for deterministic pytest collection order.
    """
    if total < 1:
        raise ValueError(f"total must be >= 1, got {total}")

    weighted: list[tuple[float, str]] = []
    for rel in files:
        path = core_dir / rel
        size = path.stat().st_size if path.exists() else 0
        weighted.append((SLOW_FILE_SECONDS.get(rel, size / BYTES_PER_SECOND), rel))

    # Longest-processing-time-first (slowest files first, tie-broken by path).
    weighted.sort(key=lambda item: (-item[0], item[1]))

    shards: list[list[str]] = [[] for _ in range(total)]
    loads: list[float] = [0.0] * total
    for seconds, rel in weighted:
        idx = min(range(total), key=lambda i: (loads[i], i))
        shards[idx].append(rel)
        loads[idx] += seconds

    return [sorted(shard) for shard in shards]


def main(argv: Sequence[str] | None = None) -> int:
    """Print the test file paths assigned to the requested 1-based shard, one per line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=True, help="1-based shard index")
    parser.add_argument("--total", type=int, required=True, help="Total number of shards")
    parser.add_argument(
        "--core-dir",
        type=Path,
        default=DEFAULT_CORE_DIR,
        help="Path to the core/ directory containing pyproject.toml",
    )
    args = parser.parse_args(argv)

    if args.total < 1 or not (1 <= args.shard <= args.total):
        parser.error(f"--shard must be between 1 and --total ({args.total}), got {args.shard}")

    files = discover_test_files(args.core_dir)
    if not files:
        print(f"No test files found under {args.core_dir}", file=sys.stderr)
        return 1

    shards = split_test_files(files, args.total, core_dir=args.core_dir)
    for rel in shards[args.shard - 1]:
        print(rel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
