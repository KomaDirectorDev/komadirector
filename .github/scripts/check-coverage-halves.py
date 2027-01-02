"""Fail unless every given raw coverage file holds branch data with at least one recorded arc.

`coverage combine` skips a file it cannot read and accepts one without a single hit, and still exits 0
when another file is good. CI runs this before it combines the two halves of Linux or Windows.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from coverage import CoverageData
from coverage.exceptions import CoverageException


def problem_with(path: Path) -> str | None:
    """Return why the raw coverage file `path` cannot count as a half, or None when it can."""
    if not path.is_file():
        return "the file is missing"
    if path.stat().st_size == 0:
        return "the file is empty"
    data = CoverageData(basename=str(path))
    try:
        data.read()
        if not data.has_arcs():
            return "it has no branch data"
        if not any(data.arcs(name) for name in data.measured_files()):
            return "it has no recorded arc"
    except CoverageException as e:
        return f"it cannot be read ({type(e).__name__})"
    finally:
        data.close()
    return None


def main(argv: Sequence[str] | None = None) -> int:
    """Check each file, print one line for each, and return 1 when any cannot be used."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path, help="Raw coverage data files, one per half")
    args = parser.parse_args(argv)

    failed = False
    for path in args.files:
        problem = problem_with(path)
        if problem is None:
            print(f"{path.name}: branch data found")
        else:
            failed = True
            print(f"Coverage half {path.name} cannot be used: {problem}.", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
