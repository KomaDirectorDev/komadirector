#!/usr/bin/env python3
"""Look for private and secret values in the repository and in the commits of a pull request.

Usage, from the repository root:
    python .github/scripts/check-private-values.py                      # files of the current commit
    python .github/scripts/check-private-values.py --base origin/main   # and the commits after it
    python .github/scripts/check-private-values.py --history            # and every commit

Finds common secret formats, mail addresses that are not allowed, and home paths with a user name. On a
GitHub `pull_request` event the commits come from the event payload. Every commit is checked on its own,
because a value that a later commit removes again is published all the same.

The output names the place and the kind of a finding, never the value. Exit code: 0 nothing found,
1 findings, 2 the check could not run.

Commit addresses (author, committer, and trailers such as `Co-authored-by:`): in a pull request from
this repository an address must be a GitHub noreply address or one that the base history already has. That
catches a commit made with the wrong Git identity, and needs no list of people. In a pull request from a
fork the address is its author's own choice, so it is only noted.

This guards against accidents, not against an author who hides a value on purpose: a pull request can
change this script, its allowlist and the workflow that runs it, so reviewers look at changes to them.
"""

from __future__ import annotations

import argparse
import bisect
import functools
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

log = logging.getLogger("komadirector.private_values")

ALLOWLIST = ".github/private-values/allowlist.toml"
MAIL = "mail address"
COMMIT_MAIL = "commit mail address"
HOME = "home path with a user name"
PRINT_LIMIT = 100  # places per kind of output line

# A value starts after a character that cannot belong to it, or after an escape such as \n or %3D.
_START = r"(?:(?<![A-Za-z0-9_+/-])|(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2}))"
_END = r"(?![A-Za-z0-9_+/=-])"
SecretPatterns = tuple[tuple[str, re.Pattern[str]], ...]
# Every repetition below is bounded or cannot fail after it, so that the time stays linear.
SECRETS: SecretPatterns = (
    ("GitHub token", re.compile(r"gh[pousr]_[A-Za-z0-9_]{36,}|github_pat_[A-Za-z0-9_]{60,}")),
    ("Anthropic key", re.compile(_START + r"sk-ant-[A-Za-z0-9_-]{20,}")),
    (
        "OpenAI key",
        re.compile(_START + r"sk-(?:(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{40,})"),
    ),
    (
        "AWS key",
        re.compile(
            _START
            + r"(?:AKIA|ASIA)(?![A-Z0-9]{9}EXAMPLE)[A-Z0-9]{16}"
            + _END
            + r"|(?i:aws_?secret_?access_?key)[\"']?\s{0,5}[=:]\s{0,5}[\"']?"
            r"(?![A-Za-z0-9/+]{30}EXAMPLEKEY)[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"
        ),
    ),
    (
        "Google key",
        re.compile(
            _START + r"(?:AIza[A-Za-z0-9_-]{35}" + _END + r"|GOCSPX-[A-Za-z0-9_-]{28}"
            r"|AQ\.Ab[A-Za-z0-9_-]{40,}|ya29\.[A-Za-z0-9_-]{30,})"
        ),
    ),
    (
        "Slack key",
        re.compile(
            _START + r"(?:xox[a-z]-[A-Za-z0-9-]{20,}|xapp-[0-9]-[A-Za-z0-9-]{20,})"
            r"|hooks\.slack\.com/services/T[A-Z0-9]{6,20}/B[A-Z0-9]{6,20}/[A-Za-z0-9]{16,}"
        ),
    ),
    # The header alone is no secret: key data must follow it, after optional header lines.
    (
        "private key block",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]{1,20} ){0,3}PRIVATE KEY(?: BLOCK)?-----"
            r"(?:(?!-----END)[\s\S]){0,400}?[A-Za-z0-9+/]{40}"
        ),
    ),
)

# In a file name a slash, dash or underscore next to a value separates it. In contents these characters
# mean encoded data, where a match is chance.
_NAME_SECRETS: SecretPatterns = tuple(
    (
        kind,
        re.compile(pattern.pattern.replace(_START, "(?<![A-Za-z0-9])").replace(_END, "(?![A-Za-z0-9])")),
    )
    for kind, pattern in SECRETS
)
# Parts of a file name that are never printed: anything like a key, and characters that addresses, encoded
# text and Windows paths need. Hiding a harmless name costs nothing.
_HIDE_PART = re.compile(
    "|".join([r"[@%\\]", *(p.pattern.replace(_START, "").replace(_END, "") for _, p in SECRETS)])
)

_LOCAL_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-")
_MAIL_DOMAIN = re.compile(
    r"(?<=[A-Za-z0-9._%+-])@((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.){1,10}[A-Za-z]{2,63})"
    r"(?![A-Za-z0-9])"
)
_ESCAPE = re.compile("%[0-9A-Fa-f]{2}")
# Versions as in package@1.2.3 and image densities as in icon@2x.dark.png are no domains.
_NO_DOMAIN = re.compile(r"v?[0-9]+\.[0-9]+|[0-9]x\.")
# File names such as icon@dark.png look like an address.
_FILE_SUFFIX = re.compile(r"avif|[cm]?[jt]s|css|gif|html|ico|jpe?g|json|[jt]sx|png|svg|tgz|webp", re.I)
# Some of these are also top-level domains, so only file names use them.
_NAME_SUFFIX = re.compile(
    rf"(?:\.(?:min|tar))?\.(?:{_FILE_SUFFIX.pattern}|csv|gz|log|md|pdf|pem|py|sh|toml|txt|xml|ya?ml|zip)$",
    re.I,
)
_EXAMPLE_DOMAIN = re.compile(r"(?:.+\.)?(?:example\.(?:com|net|org)|example|invalid|test|localhost)", re.I)

_HOME_PATH = re.compile(
    r"(?:"
    r"(?:[A-Za-z]:|/(?:mnt/|cygdrive/)?[A-Za-z])[\\/]{1,8}(?i:Users)"  # Windows, Git Bash, WSL
    r"|(?:(?<![\w.~$})%-])|(?<=\\[nrt]))(?:/Users|(?:/var)?/home)"  # macOS, Linux
    r"|(?i:wsl(?:\$|\.localhost))[\\/]{1,4}[\w.-]{1,40}[\\/]{1,4}home"  # Linux home seen from Windows
    r")[\\/]{1,8}(\w[\w.+@~-]{0,63})"
)
# Documented in docs/contributing.md. The last part holds system folders and the CI runner's own homes.
_PLACEHOLDER_USER = re.compile(
    r"\w|alice|bob|example|me|name|someone|user|user[_-]?name|you|your[_-]?name"
    r"|all|default|public|shared|runner|runneradmin"
)

_TRAILER = re.compile(r"[A-Za-z][A-Za-z-]{0,40}-by:\s", re.I)
_IDENTITY = re.compile(r"(.*?) ?<([^<>]*)> -?[0-9]+ [+-][0-9]{4}")
_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Printable text inside binary data, one or two (UTF-16) bytes per character. Short runs are chance.
_BINARY_TEXT = re.compile(rb"[\t\r\n\x20-\x7e]{8,}|(?:[\t\r\n\x20-\x7e]\x00){8,}")


class CheckError(Exception):
    """The check could not run; the message is safe to print."""


@dataclass(frozen=True)
class Match:
    """One value found in a text; `value` never appears in the representation."""

    kind: str
    line: int  # 0 inside binary data
    value: str = field(repr=False)


def _mail_allowed(address: str) -> bool:
    """Return whether the general rules allow an address everywhere."""
    local, _, domain = address.casefold().rpartition("@")
    return (
        bool(_EXAMPLE_DOMAIN.fullmatch(domain))
        or domain == "users.noreply.github.com"
        or (domain == "github.com" and local in {"noreply", "git"})  # `git` is the SSH remote's user
    )


def _find_mails(text: str) -> Iterator[tuple[int, str]]:
    """Yield offset and text of every address, allowed ones included."""
    for found in _MAIL_DOMAIN.finditer(text):
        domain = found[1]
        if _FILE_SUFFIX.fullmatch(domain.rpartition(".")[2]) or _NO_DOMAIN.match(domain):
            continue
        start = found.start()
        limit = max(0, start - 64)
        while start > limit and text[start - 1] in _LOCAL_CHARS:
            start -= 1
        yield start, text[start : found.end()]


def _find(text: str, secrets: SecretPatterns, mails: Iterable[tuple[int, str]]) -> list[tuple[int, str, str]]:
    """Return offset, kind and text of every private value in a text as it stands, in reading order."""
    hits = [(found.start(), kind, found[0]) for kind, pattern in secrets for found in pattern.finditer(text)]
    hits += [(at, MAIL, address) for at, address in mails if not _mail_allowed(address)]
    for found in _HOME_PATH.finditer(text):
        user = found[1].rstrip(".-").casefold()
        if not _PLACEHOLDER_USER.fullmatch(user):
            hits.append((found.start(), HOME, found[0]))
    return sorted(hits)


def _escaped_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield offset and decoded text of every line with a percent escape."""
    end = 0
    while escape := _ESCAPE.search(text, end):
        start = text.rfind("\n", 0, escape.start()) + 1
        end = text.find("\n", escape.end())
        end = len(text) if end < 0 else end
        yield start, unquote(text[start:end])


def scan_text(text: str) -> list[Match]:
    """Return the private values in a text by line; the allowlist is not applied.

    Lines with percent escapes, as in file URIs, are scanned decoded as well. A value that both forms
    show is returned once, in its decoded form.
    """
    breaks = [found.start() for found in re.finditer("\n", text)]

    def line_of(offset: int) -> int:
        return bisect.bisect_left(breaks, offset) + 1

    decoded = [
        Match(kind, line_of(start), value)
        for start, line in _escaped_lines(text)
        for _, kind, value in _find(line, SECRETS, _find_mails(line))
    ]
    places = {(match.kind, match.line) for match in decoded}
    values = {(match.kind, match.line, match.value) for match in decoded}
    plain = [Match(kind, line_of(at), value) for at, kind, value in _find(text, SECRETS, _find_mails(text))]
    plain = [
        match
        for match in plain
        if (match.kind, match.line) not in places
        or ((match.kind, match.line, match.value) not in values and not _ESCAPE.search(match.value))
    ]
    return sorted(plain + decoded, key=lambda match: match.line)


def scan_blob(data: bytes) -> list[Match]:
    """Return the private values in a file's bytes: text, UTF-16 text or binary data."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return scan_text(data.decode("utf-16", errors="replace"))
    if b"\0" not in data:
        return scan_text(data.decode("utf-8", errors="replace"))
    runs = (found[0].replace(b"\0", b"").decode("ascii") for found in _BINARY_TEXT.finditer(data))
    return [Match(match.kind, 0, match.value) for run in runs for match in scan_text(run)]


@functools.lru_cache(maxsize=1024)
def check_name(path: str) -> tuple[tuple[str, ...], tuple[str | None, ...]]:
    """Return the kinds of private values in a file name, and its parts with None for each part to hide.

    A value counts as found when the path or its percent-decoded form shows it. An address is looked for
    without the file suffix first, because the suffix looks like the end of a domain. Hiding goes further
    than finding: a part is hidden when it could hold a value, and all parts when a value spans several.
    """
    kinds: dict[str, None] = {}
    hide_all = False
    for name in dict.fromkeys((path, unquote(path))):
        stem = _NAME_SUFFIX.sub("", name)
        hits = _find(name, _NAME_SECRETS, list(_find_mails(stem)) or list(_find_mails(name)))
        kinds.update(dict.fromkeys(kind for _, kind, _ in hits))
        hide_all = hide_all or any("/" in value for _, _, value in hits)
    parts = path.split("/")
    return tuple(kinds), tuple(None if hide_all or _HIDE_PART.search(part) else part for part in parts)


@dataclass
class Report:
    """Places and kinds to print: `findings` fail the check, `notes` do not."""

    findings: dict[str, None] = field(default_factory=dict)  # used as ordered sets
    notes: dict[str, None] = field(default_factory=dict)
    _hidden: dict[str, int] = field(default_factory=dict, repr=False)

    def _show_name(self, path: str) -> str:
        """Return a file name as one quoted ASCII string without line breaks or workflow commands.

        Hidden parts show a running number that stands for the file, so that files stay apart.
        """
        parts = check_name(path)[1]
        if None in parts:
            mark = f"<hidden {self._hidden.setdefault(path, len(self._hidden) + 1)}>"
            parts = tuple(mark if part is None else part for part in parts)
        shown = json.dumps("/".join(part or "" for part in parts))
        return shown.replace("::", r"\u003a\u003a").replace("##", r"\u0023\u0023")

    def add(
        self, kind: str, where: str, *, commit: str = "", path: str | None = None, note: bool = False
    ) -> None:
        """Add one finding or note, once per place and kind.

        Every printed place is made here, so that a file name never gets out unchecked.

        Args:
            kind: What was found.
            where: The place inside the file or commit, in the script's own words.
            commit: Commit ID, for a value that a commit adds.
            path: File name as Git has it.
            note: Whether the place is only noted.
        """
        place = [f"commit {commit[:12]}"] if commit else []
        if path is not None:
            place.append(f"file {self._show_name(path)}")
        (self.notes if note else self.findings)[f"{' '.join([*place, where])}: {kind}"] = None


def _print_places(label: str, places: Iterable[str], suffix: str = "") -> None:
    """Print the first places and how many more there are."""
    places = list(places)
    for place in places[:PRINT_LIMIT]:
        print(f"{label}: {place}{suffix}")
    if len(places) > PRINT_LIMIT:
        print(f"{label}: {len(places) - PRINT_LIMIT} more, not shown")


class Repository:
    """Read-only access to one Git repository; nothing goes through a shell."""

    def __init__(self, root: Path) -> None:
        """Remember the repository folder."""
        self.root = root
        self._objects: subprocess.Popen[bytes] | None = None
        self._scan = functools.lru_cache(maxsize=4096)(self._scan_object)

    def git(self, *args: str) -> bytes:
        """Run a Git command and return its output."""
        proc = subprocess.run(["git", *args], cwd=self.root, capture_output=True, check=False)
        if proc.returncode != 0:
            raise CheckError(f"git {args[0]} failed (exit code {proc.returncode})")
        return proc.stdout

    def commit_id(self, revision: str) -> str | None:
        """Return the commit ID of a revision, or None when it is not in this checkout."""
        try:
            raw = self.git("rev-parse", "--verify", "--quiet", "--end-of-options", revision + "^{commit}")
        except CheckError:
            return None
        return raw.decode("ascii").strip()

    def read(self, object_id: str) -> bytes:
        """Return the content of an object through one Git process that serves all of them."""
        if self._objects is None:
            self._objects = subprocess.Popen(
                ["git", "cat-file", "--batch"], cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE
            )
        stdin, stdout = self._objects.stdin, self._objects.stdout
        assert stdin and stdout
        stdin.write(object_id.encode("ascii") + b"\n")
        stdin.flush()
        header = stdout.readline().split()
        if len(header) != 3:
            raise CheckError("an object is missing from this checkout")
        size = int(header[2])
        data = stdout.read(size + 1)[:-1]
        if len(data) != size:
            raise CheckError("an object could not be read")
        return data

    def close(self) -> None:
        """Stop the Git process that `read` started."""
        if self._objects is not None:
            self._objects.communicate()
            self._objects = None

    def _scan_object(self, blob: str) -> tuple[Match, ...]:
        return tuple(scan_blob(self.read(blob)))

    def scan(self, blob: str) -> tuple[Match, ...]:
        """Return the matches in a blob; an all-zero ID stands for a file that does not exist."""
        return self._scan(blob) if blob.strip("0") else ()

    def tree(self, commit: str) -> Iterator[tuple[str, str]]:
        """Yield path and blob ID of every file of a commit; submodules have none."""
        for record in self.git("ls-tree", "-r", "-z", commit).split(b"\0"):
            if record:
                meta, _, path = record.partition(b"\t")
                _, kind, blob = meta.decode("ascii").split()
                if kind == "blob":
                    yield path.decode("utf-8", "surrogateescape"), blob

    def changes(self, commit: str) -> Iterator[tuple[str, str, list[str]]]:
        """Yield path, new blob ID and each parent's blob ID of the files a commit changes.

        For a merge these are only the files that differ from every parent.
        """
        raw = self.git(
            *("diff-tree", "--no-commit-id", "--root", "-r", "-c", "--raw", "-z"),
            *("--no-renames", "--no-abbrev", commit),
        )
        tokens = iter(raw.split(b"\0"))
        for meta in tokens:
            if not meta:
                continue
            path = next(tokens).decode("utf-8", "surrogateescape")
            fields = meta.decode("ascii").split()
            parents = len(fields[0]) - len(fields[0].lstrip(":"))
            modes, blobs = fields[: parents + 1], fields[parents + 1 : 2 * parents + 2]
            files = [b if m.lstrip(":") != "160000" else "0" for m, b in zip(modes, blobs, strict=True)]
            yield path, files[-1], files[:-1]


def load_allowlist(repo: Repository, commit: str) -> dict[str, frozenset[str]]:
    """Return the files each allowlisted address may appear in, as the checked commit has them."""
    blob = dict(repo.tree(commit)).get(ALLOWLIST)
    if blob is None:
        return {}
    try:
        data = tomllib.loads(repo.read(blob).decode("utf-8"))
    except ValueError as exc:
        raise CheckError(f"the allowlist cannot be read ({type(exc).__name__})") from None
    entries = data.get("address", [])
    if not isinstance(entries, list) or set(data) - {"address"}:
        raise CheckError("the allowlist may only hold [[address]] entries")
    allowed: dict[str, frozenset[str]] = {}
    for number, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise CheckError(f"allowlist entry {number} is a plain value, not an [[address]] table")
        address, paths, reason = (entry.get(key) for key in ("address", "paths", "reason"))
        if (
            not isinstance(address, str)
            or [found for _, found in _find_mails(address)] != [address]
            or not isinstance(paths, list)
            or not paths
            or not all(isinstance(path, str) for path in paths)
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise CheckError(f"allowlist entry {number} needs one full address, its paths and a reason")
        key = address.casefold()
        allowed[key] = allowed.get(key, frozenset()) | {*paths, ALLOWLIST}
    return allowed


class Checker:
    """Collect the findings of one checked commit and of the commits that lead to it."""

    def __init__(self, repo: Repository, head: str) -> None:
        """Load the allowlist of the checked commit."""
        self.repo = repo
        self.head = head
        self.allowed = load_allowlist(repo, head)
        self.report = Report()

    def _add(self, path: str, matches: Iterable[Match], commit: str = "") -> None:
        for match in matches:
            if match.kind == MAIL and path in self.allowed.get(match.value.casefold(), ()):
                continue
            where = f"line {match.line}" if match.line else "(binary)"
            self.report.add(match.kind, where, commit=commit, path=path)

    def _add_name(self, path: str, commit: str = "") -> None:
        for kind in check_name(path)[0]:
            self.report.add(kind, "name", commit=commit, path=path)

    def check_files(self) -> int:
        """Check names and contents of all tracked files; return their number."""
        files = list(self.repo.tree(self.head))
        for path, blob in files:
            self._add_name(path)
            self._add(path, self.repo.scan(blob))
        return len(files)

    def check_commit(self, commit: str, known: frozenset[str], *, fork: bool) -> None:
        """Check what one commit adds, its message and its addresses."""
        for path, blob, parents in self.repo.changes(commit):
            if not blob.strip("0"):
                continue  # deleted, or a submodule
            if not any(parent.strip("0") for parent in parents):
                self._add_name(path, commit)
            before = {(match.kind, match.value) for parent in parents for match in self.repo.scan(parent)}
            added = [match for match in self.repo.scan(blob) if (match.kind, match.value) not in before]
            self._add(path, added, commit)

        raw = self.repo.read(commit).decode("utf-8", "replace")
        headers, _, message = raw.partition("\n\n")
        for line in headers.split("\n"):
            role, _, identity = line.partition(" ")
            found = _IDENTITY.fullmatch(identity) if role in {"author", "committer"} else None
            if found:
                addresses = [address for _, address in _find_mails(found[1])]
                self._add_identity(commit, role, [*addresses, found[2]], known, fork=fork)
        trailers = {
            number: [address for _, address in _find_mails(line)]
            for number, line in enumerate(message.split("\n"), start=1)
            if _TRAILER.match(line)
        }
        for number, addresses in trailers.items():
            self._add_identity(commit, f"message line {number}", addresses, known, fork=fork)
        for match in scan_text(message):
            if match.kind != MAIL or match.line not in trailers:
                self.report.add(match.kind, f"message line {match.line}", commit=commit)

    def _add_identity(
        self, commit: str, where: str, addresses: Iterable[str], known: frozenset[str], *, fork: bool
    ) -> None:
        for address in addresses:
            if address and not _mail_allowed(address) and address.casefold() not in known:
                self.report.add(COMMIT_MAIL, where, commit=commit, note=fork)


def known_addresses(repo: Repository, base: str) -> frozenset[str]:
    """Return the author and committer addresses in the history of a commit."""
    raw = repo.git("log", "--format=%ae%n%ce", base).decode("utf-8", "replace")
    return frozenset(raw.casefold().split("\n"))


def read_event(path: Path) -> tuple[str, str, bool]:
    """Return base commit, head commit and whether a fork sent the pull request."""
    try:
        pull = json.loads(path.read_text(encoding="utf-8"))["pull_request"]
        base, head = pull["base"], pull["head"]
        ids = {"base": base["sha"], "head": head["sha"]}
        # The head repository is null once a fork is deleted.
        fork = (head.get("repo") or {}).get("full_name") != base["repo"]["full_name"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CheckError(f"the pull request event cannot be read ({type(exc).__name__})") from None
    for name, value in ids.items():
        if not isinstance(value, str) or not _COMMIT_ID.fullmatch(value):
            raise CheckError(f"the pull request event has no valid {name} commit")
    return ids["base"], ids["head"], fork


def _require(repo: Repository, revision: str, name: str) -> str:
    commit = repo.commit_id(revision)
    if commit is None:
        raise CheckError(
            f"the {name} commit is not in this checkout, so the commits cannot be checked;"
            " fetch the full history (fetch-depth: 0 in the workflow)"
        )
    return commit


def run(args: argparse.Namespace, repo: Repository) -> Report:
    """Check the files of the current commit and the commits the arguments or the event select."""
    checked = _require(repo, "HEAD", "current")
    base, head, fork = args.base, checked, args.fork
    event_path = args.event_path
    local = args.base or args.history
    if not event_path and not local and os.environ.get("GITHUB_EVENT_NAME") == "pull_request":
        event_path = Path(os.environ.get("GITHUB_EVENT_PATH", ""))
    if event_path:
        base, head, fork = read_event(event_path)

    commits: list[str] = []
    known: frozenset[str] = frozenset()
    if base or args.history:
        if repo.git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise CheckError("this is a shallow checkout that can hide commits; use fetch-depth: 0")
        head = _require(repo, head, "head")
        selection = [head]
        if base:
            base = _require(repo, base, "base")
            known = known_addresses(repo, base)
            selection.append("^" + base)
            # GitHub checks out a test merge of the pull request into the current base, which can be
            # newer than the event's base. Its commits do not belong to the pull request.
            if event_path and repo.commit_id("HEAD^2") == head:
                selection.append("^" + _require(repo, "HEAD^1", "current base"))
        commits = repo.git("rev-list", "--reverse", *selection).decode("ascii").split()

    log.info("checking the current commit's files and %d commit(s)", len(commits))
    checker = Checker(repo, checked)
    files = checker.check_files()
    for commit in commits:
        checker.check_commit(commit, known, fork=fork)
    found, notes = len(checker.report.findings), len(checker.report.notes)
    print(f"Checked {files} file(s) and {len(commits)} commit(s): {found} finding(s), {notes} note(s).")
    return checker.report


def main(argv: list[str] | None = None) -> int:
    """Run the check from the command line and return its exit code."""
    parser = argparse.ArgumentParser(description="Look for private and secret values.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Git repository root.")
    parser.add_argument("--fork", action="store_true", help="Only note commit addresses, as for a fork.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--base", help="Also check the commits after this revision.")
    mode.add_argument("--history", action="store_true", help="Also check every commit.")
    mode.add_argument("--event-path", type=Path, help="Take the commits from this pull request event.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    repo = Repository(args.repo_root)
    try:
        report = run(args, repo)
    except CheckError as exc:
        log.error("private value check could not run")
        print(f"::error::Private value check could not run: {exc}", file=sys.stderr)
        return 2
    finally:
        repo.close()
    _print_places("note", report.notes, " (becomes public with the commit)")
    _print_places("finding", report.findings)
    if report.findings:
        print(
            f"::error::{len(report.findings)} private or secret value(s) found. A pushed value counts as"
            " leaked: replace a secret now. See docs/contributing.md, Private and secret values."
        )
    return 1 if report.findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
