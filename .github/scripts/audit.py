"""Dependency audit: known advisories in the app's npm tree and the core's Python tree.

Usage: python .github/scripts/audit.py   (from the repository root, in a venv with pip-audit from
.github/audit/pip-audit-requirements.txt; npm on PATH)

- npm: `npm audit --package-lock-only` on app/package-lock.json (every dependency, development tools
  included: electron-builder packages the installer). Always against the public registry over HTTPS,
  whatever registry the machine's npm configuration names.
- Python: pip-audit on every package pinned in core/uv.lock (the core, all plugins and the
  development tools, for every platform), core/packaging/build-requirements.txt (the bundle's build
  backend) and docs/requirements.txt. pip-audit reports no severity, so each
  Python advisory's severity is read from its GitHub advisory (GHSA) record in OSV; one without a
  severity counts as high.

Fails on a high or critical advisory that .github/audit/allowlist.toml does not list, and on an
allowlist entry past its expiry date. Moderate and low advisories, and entries that no longer match
anything, are reported in the step summary and as warnings only.
"""

import datetime
import functools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("komadirector.audit")

ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = ROOT / ".github" / "audit" / "allowlist.toml"
NPM_REGISTRY = "https://registry.npmjs.org/"
OSV_VULN = "https://api.osv.dev/v1/vulns/"
FAILING = {"high", "critical"}
SEVERITY_ORDER = ["critical", "high", "moderate", "low", "unknown"]
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)")


@dataclass
class Advisory:
    ecosystem: str  # "npm" or "pypi"
    package: str
    version: str
    id: str
    aliases: set[str]
    severity: str  # critical, high, moderate, low or unknown
    title: str
    allowed_by: "Entry | None" = None


@dataclass(frozen=True)
class SkippedPackage:
    """A dependency row skipped by ``pip-audit`` (for example PyPI 404), leaving a coverage gap."""

    ecosystem: str
    package: str
    version: str | None
    reason: str


@dataclass
class Entry:
    ecosystem: str
    package: str
    ids: set[str]
    reason: str
    expires: datetime.date
    matched: set[str] = field(default_factory=set)


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def load_allowlist() -> list[Entry]:
    with ALLOWLIST.open("rb") as file:
        data = tomllib.load(file)
    entries = []
    for raw in data.get("advisory", []):
        missing = {"ecosystem", "package", "ids", "reason", "expires"} - raw.keys()
        if missing:
            raise ValueError(f"{ALLOWLIST.name}: an entry lacks {sorted(missing)}: {raw}")
        if raw["ecosystem"] not in {"npm", "pypi"}:
            raise ValueError(f"{ALLOWLIST.name}: unknown ecosystem {raw['ecosystem']!r}")
        if not isinstance(raw["expires"], datetime.date) or not raw["reason"].strip():
            raise ValueError(f"{ALLOWLIST.name}: {raw['package']} needs a reason and an expires date")
        entries.append(
            Entry(raw["ecosystem"], normalize(raw["package"]), set(raw["ids"]), raw["reason"], raw["expires"])
        )
    return entries


def npm_advisories() -> list[Advisory]:
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("npm is not on PATH")
    result = subprocess.run(
        [npm, "audit", "--package-lock-only", "--json", f"--registry={NPM_REGISTRY}"],
        cwd=ROOT / "app",
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"npm audit gave no report:\n{result.stdout}\n{result.stderr}") from None
    if "error" in report or "vulnerabilities" not in report:
        raise RuntimeError(f"npm audit failed: {report.get('error', report)}")
    advisories: dict[tuple[str, str], Advisory] = {}
    for vulnerability in report["vulnerabilities"].values():
        for via in vulnerability["via"]:
            if isinstance(via, str):  # a dependency that is vulnerable itself, reported under its own name
                continue
            match = re.search(r"GHSA(-[23456789cfghjmpqrvwx]{4}){3}", via.get("url", ""))
            advisory_id = match.group(0) if match else f"npm-{via['source']}"
            advisories[(via["name"], advisory_id)] = Advisory(
                "npm",
                normalize(via["name"]),
                via.get("range", ""),
                advisory_id,
                set(),
                via.get("severity", "unknown"),
                via.get("title", ""),
            )
    return list(advisories.values())


def python_pin_batches() -> list[list[str]]:
    """Return conflict-free batches covering every distinct pinned ``(name, version)`` pair.

    ``pip-audit --requirement`` rejects duplicate package names in one file, so when locked
    environments pin different versions of the same package (for example ``idna`` in
    ``core/uv.lock`` vs ``docs/requirements.txt``), additional versions are placed into
    subsequent batches so every distinct pinned version is audited.
    """
    with (ROOT / "core" / "uv.lock").open("rb") as file:
        lock = tomllib.load(file)
    by_name: dict[str, dict[str, str]] = {}
    for package in lock["package"]:
        if "registry" in package.get("source", {}):
            norm = normalize(package["name"])
            by_name.setdefault(norm, {})[package["version"]] = f"{package['name']}=={package['version']}"
    for extra in (
        ROOT / "core" / "packaging" / "build-requirements.txt",
        ROOT / "docs" / "requirements.txt",
    ):
        for line in extra.read_text(encoding="utf-8").splitlines():
            match = PIN.match(line.strip())
            if match:
                norm = normalize(match.group(1))
                version = match.group(2)
                by_name.setdefault(norm, {}).setdefault(version, f"{match.group(1)}=={version}")

    batches: list[list[str]] = []
    for norm in sorted(by_name):
        versions = sorted(by_name[norm].items())
        for idx, (_, spec) in enumerate(versions):
            while len(batches) <= idx:
                batches.append([])
            batches[idx].append(spec)
    return batches


def python_pins() -> list[str]:
    """Return all distinct pinned Python ``name==version`` specs across every locked environment."""
    return sorted({spec for batch in python_pin_batches() for spec in batch})


@functools.cache
def osv_severity(ids: frozenset[str]) -> str:
    for advisory_id in sorted(ids):
        if not advisory_id.startswith("GHSA-"):
            continue
        with urllib.request.urlopen(OSV_VULN + advisory_id, timeout=30) as response:
            record = json.load(response)
        severity = str(record.get("database_specific", {}).get("severity", "")).lower()
        if severity in SEVERITY_ORDER:
            return severity
    return "unknown"


def parse_pip_audit_report(report: dict[str, Any]) -> tuple[list[Advisory], list[SkippedPackage]]:
    """Parse one ``pip-audit --format json`` report, handling skipped rows without aborting.

    ``pip-audit`` emits rows like ``{"name": ..., "skip_reason": ...}`` without ``version`` or
    ``vulns`` when a package cannot be audited (for example PyPI 404). Those rows are recorded as
    :class:`SkippedPackage` coverage gaps while all remaining rows continue to be parsed.

    Args:
        report: Decoded JSON object produced by ``pip-audit --format json``.

    Returns:
        Tuple ``(advisories, skipped_packages)`` parsed from this report.
    """
    advisories: dict[tuple[str, str, str], Advisory] = {}
    skipped: dict[tuple[str, str | None, str], SkippedPackage] = {}
    for dependency in report.get("dependencies", []):
        norm_name = normalize(str(dependency["name"]))
        skip_reason = dependency.get("skip_reason")
        if skip_reason is not None or "version" not in dependency:
            reason = str(skip_reason or "pip-audit omitted version and vulnerability data")
            raw_version = dependency.get("version")
            ver = str(raw_version) if raw_version is not None else None
            log.warning("pip-audit skipped package %s (%s)", norm_name, reason)
            skipped[(norm_name, ver, reason)] = SkippedPackage("pypi", norm_name, ver, reason)
            continue
        version = str(dependency["version"])
        for vuln in dependency.get("vulns", []):
            aliases = set(vuln.get("aliases", []))
            advisories[(norm_name, version, vuln["id"])] = Advisory(
                "pypi",
                norm_name,
                version,
                vuln["id"],
                aliases,
                osv_severity(frozenset({vuln["id"], *aliases})),
                vuln.get("description", "").splitlines()[0][:120] if vuln.get("description") else "",
            )
    return list(advisories.values()), list(skipped.values())


def python_advisories() -> tuple[list[Advisory], list[SkippedPackage]]:
    """Run ``pip-audit`` across every conflict-free batch of distinct Python ``(name, version)`` pins.

    Returns:
        Tuple ``(advisories, skipped_packages)`` aggregated across all batches.
    """
    advisories: dict[tuple[str, str, str], Advisory] = {}
    skipped: dict[tuple[str, str | None, str], SkippedPackage] = {}
    with tempfile.TemporaryDirectory() as folder:
        batches = python_pin_batches()
        log.info("running pip-audit across %d Python requirement batch(es)", len(batches))
        for batch_index, batch in enumerate(batches):
            requirements = Path(folder) / f"requirements-{batch_index}.txt"
            report_file = Path(folder) / f"pip-audit-{batch_index}.json"
            requirements.write_text("\n".join(batch) + "\n", encoding="utf-8")
            # --no-deps: the list is already the complete locked set; --disable-pip: nothing is installed.
            result = subprocess.run(
                [sys.executable, "-m", "pip_audit", "--requirement", str(requirements), "--no-deps",
                 "--disable-pip", "--progress-spinner", "off", "--format", "json", "--output", str(report_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            if not report_file.exists():
                raise RuntimeError(f"pip-audit gave no report:\n{result.stdout}\n{result.stderr}")
            report = json.loads(report_file.read_text(encoding="utf-8"))
            batch_advisories, batch_skipped = parse_pip_audit_report(report)
            for advisory in batch_advisories:
                advisories[(advisory.package, advisory.version, advisory.id)] = advisory
            for gap in batch_skipped:
                skipped[(gap.package, gap.version, gap.reason)] = gap
    return list(advisories.values()), sorted(skipped.values(), key=lambda s: (s.package, s.version or "", s.reason))


def format_audit_summary(
    advisories: list[Advisory],
    expired: list[Entry],
    stale: list[Entry],
    skipped: list[SkippedPackage],
) -> str:
    """Format the markdown audit summary including advisories, allowlist notes, and skipped coverage gaps.

    Args:
        advisories: Sorted list of detected advisories.
        expired: Allowlist entries past their expiry date.
        stale: Allowlist entries with IDs no longer reported.
        skipped: Packages skipped by ``pip-audit`` (coverage gaps).

    Returns:
        Markdown summary string ending with a trailing newline.
    """
    lines = ["### Dependency audit", ""]
    if advisories:
        lines += ["| Severity | Ecosystem | Package (npm: affected range) | Advisory | Allowlisted until | Title |", "|---|---|---|---|---|---|"]
        for a in advisories:
            until = a.allowed_by.expires.isoformat() if a.allowed_by else ""
            title = a.title.replace("|", "\\|")
            lines.append(f"| {a.severity} | {a.ecosystem} | {a.package} {a.version} | {a.id} | {until} | {title} |")
    else:
        lines.append("No known advisories.")
    lines.append("")
    if skipped:
        lines.append("#### Audit coverage gaps (skipped packages)")
        lines.append("")
        for gap in skipped:
            pkg_label = f"{gap.package} {gap.version}" if gap.version else gap.package
            lines.append(f"- Skipped ({gap.ecosystem}): {pkg_label}: {gap.reason}")
        lines.append("")
    for e in expired:
        lines.append(f"- Expired allowlist entry ({e.expires}): {e.ecosystem} {e.package}: review and renew or remove it.")
    for e in stale:
        lines.append(f"- Allowlist ids no longer reported ({e.ecosystem} {e.package}): {', '.join(sorted(e.ids - e.matched))}; remove them.")
    return "\n".join(lines) + "\n"


def main() -> int:
    """Run the npm and Python dependency audits and write the GitHub Actions summary."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    today = datetime.datetime.now(datetime.UTC).date()
    entries = load_allowlist()
    py_advisories, py_skipped = python_advisories()
    advisories = npm_advisories() + py_advisories
    for advisory in advisories:
        for entry in entries:
            if entry.ecosystem == advisory.ecosystem and entry.package == advisory.package:
                hits = entry.ids & ({advisory.id} | advisory.aliases)
                if hits:
                    advisory.allowed_by = entry
                    entry.matched |= hits

    blocking = [a for a in advisories if a.severity in FAILING | {"unknown"} and not a.allowed_by]
    expired = [e for e in entries if e.expires < today]
    stale = [e for e in entries if e.ids - e.matched]
    advisories.sort(key=lambda a: (SEVERITY_ORDER.index(a.severity), a.ecosystem, a.package, a.id))

    summary = format_audit_summary(advisories, expired, stale, py_skipped)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(summary)

    for gap in py_skipped:
        pkg_label = f"{gap.package} {gap.version}" if gap.version else gap.package
        print(f"::warning::Audit coverage gap ({gap.ecosystem}): {pkg_label} skipped: {gap.reason}")
    for e in stale:
        print(f"::warning::Allowlist ids no longer reported for {e.ecosystem} {e.package}: {', '.join(sorted(e.ids - e.matched))}")
    for a in advisories:
        if a.severity not in FAILING | {"unknown"} and not a.allowed_by:
            print(f"::warning::{a.severity} advisory {a.id} in {a.ecosystem} {a.package} {a.version}: {a.title}")
    for e in expired:
        print(f"::error::Allowlist entry for {e.ecosystem} {e.package} expired on {e.expires}")
    for a in blocking:
        print(f"::error::{a.severity} advisory {a.id} in {a.ecosystem} {a.package} {a.version}: {a.title}")
    return 1 if blocking or expired else 0


if __name__ == "__main__":
    sys.exit(main())
