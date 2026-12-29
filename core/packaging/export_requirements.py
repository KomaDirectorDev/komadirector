"""Export the hash-pinned runtime requirements of the core bundle from `uv.lock`.

Only the core's runtime dependencies and those of the plugins bundled with it are exported, never
the dev group. Markers are evaluated for the interpreter that runs this script, so run it with the
bundle's own Python (`build-bundle.ps1` does).

Usage: python export_requirements.py <uv.lock> <out.txt> [--plugin komadirector-gemini ...]
"""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path
from typing import Any

# The bundle's Python always has pip at build time; its vendored marker evaluator matches the
# installer that reads the exported file.
from pip._vendor.packaging.markers import Marker

CORE = "komadirector-core"
PYPI = "https://pypi.org/simple"


def export(lock_path: Path, plugins: list[str]) -> list[str]:
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages: dict[str, dict[str, Any]] = {p["name"]: p for p in lock["package"]}
    if len(packages) != len(lock["package"]):
        raise ValueError("the exporter expects one version per package")
    roots = [CORE, *plugins]
    pending: list[dict[str, Any]] = []
    for root in roots:
        if root not in packages:
            raise ValueError(f"{root} is not in {lock_path}")
        pending.extend(packages[root].get("dependencies", []))
    visited: set[str] = set(roots)
    visited_extras: set[tuple[str, str]] = set()
    requirements: list[str] = []
    while pending:
        dependency = pending.pop()
        marker = dependency.get("marker")
        if marker and not Marker(marker).evaluate():
            continue
        name = dependency["name"]
        package = packages[name]
        for extra in dependency.get("extra", []):
            if (name, extra) not in visited_extras:
                visited_extras.add((name, extra))
                pending.extend(package["optional-dependencies"][extra])
        if name in visited:
            continue
        visited.add(name)
        pending.extend(package.get("dependencies", []))
        source = package["source"]
        if "editable" in source:
            raise ValueError(f"{name} is a local package; bundle it with --plugin, not as a dependency")
        if source.get("registry") != PYPI:
            raise ValueError(f"unsupported lock source for {name}: {source}")
        # Wheels only: the bundle never builds a dependency from source.
        hashes = " ".join(f"--hash={wheel['hash']}" for wheel in package.get("wheels", []))
        if not hashes:
            raise ValueError(f"{name} has no wheels in the lock")
        requirements.append(f"{name}=={package['version']} {hashes}")
    return sorted(requirements)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("lock", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--plugin", action="append", default=[], help="a bundled plugin package name")
    args = ap.parse_args()
    lines = export(args.lock, args.plugin)
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
