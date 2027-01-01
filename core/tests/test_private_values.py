"""Tests for .github/scripts/check-private-values.py.

Values that look private are put together at run time, so that no scanner reacts to this file.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "check-private-values.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module", autouse=True)
def _no_runner_environment() -> Iterator[None]:
    """Remove the CI runner's `GITHUB_*` values, so that no test or child process sees the real event.

    It covers the whole module, because the shared template repository is created before a test's own
    fixtures. A test that needs an event sets it itself.
    """
    with pytest.MonkeyPatch.context() as patch:
        for name in [name for name in os.environ if name.upper().startswith("GITHUB_")]:
            patch.delenv(name)
        yield


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("check_private_values", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the script loads
    spec.loader.exec_module(module)
    return module


CHECK = _load_script()

BODY = "aB3dE5gH7jK9mN2pQ4rS6tU8vW1xY0zC" * 3
GITHUB_TOKEN = "gh" + "p_" + BODY[:36]
KEY_HEADER = "-----BEGIN " + "RSA PRIVATE" + " KEY-----"
KEY_FOOTER = "-----END " + "RSA PRIVATE" + " KEY-----"
PRIVATE_KEY = f"{KEY_HEADER}\n{BODY[:64]}\n{KEY_FOOTER}\n"


def _mail(local: str = "jane.doe", domain: str = "unlisted-mail.dev") -> str:
    return local + "@" + domain


MAIL = _mail()
TEAM_MAIL = _mail("maintainer")


def _home(name: str = "jdoe", style: str = "linux") -> str:
    prefix = {"linux": "/ho" + "me/", "mac": "/Us" + "ers/", "windows": "C:\\Us" + "ers\\"}[style]
    return prefix + name


def _shown(path: str) -> str:
    """Return a file name as the first finding of a run would print it."""
    report = CHECK.Report()
    report.add("kind", "place", path=path)
    (line,) = report.findings
    return str(line).removeprefix("file ").removesuffix(" place: kind")


def _kinds(text: str) -> list[str]:
    return [match.kind for match in CHECK.scan_text(text)]


# --- patterns -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (GITHUB_TOKEN, "GitHub token"),
        ("gh" + "s_" + BODY[:36], "GitHub token"),
        ("github" + "_pat_" + BODY[:22] + "_" + BODY[:59], "GitHub token"),
        ("sk-" + "ant-api03-" + BODY[:80], "Anthropic key"),
        ("sk-" + "proj-" + BODY[:60], "OpenAI key"),
        ("sk-" + BODY[:48], "OpenAI key"),
        ("AK" + "IA" + "Q3EGRT5YHJ7KLM2N", "AWS key"),
        ("aws_secret_" + 'access_key = "' + BODY[:40] + '"', "AWS key"),
        ("AI" + "za" + BODY[:35], "Google key"),
        ("GOC" + "SPX-" + BODY[:28], "Google key"),
        ("xox" + "b-123456789012-" + BODY[:24], "Slack key"),
        ("https://hooks.slack" + ".com/services/T0AB12CD3/B0AB12CD3/" + BODY[:24], "Slack key"),
        (PRIVATE_KEY, "private key block"),
        (PRIVATE_KEY.replace("\n", "\\n"), "private key block"),
        (
            KEY_HEADER + "\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,00FF\n\n" + BODY[:64],
            "private key block",
        ),
    ],
)
def test_common_secret_formats_are_found(value: str, kind: str) -> None:
    """Each secret format is found alone, in an assignment and after an escaped line break."""
    for text in (value, f"KEY={value}", f'"line\\n{value}"'):
        assert _kinds(text) == [kind]


@pytest.mark.parametrize(
    "text",
    [
        "a task-" + "proj-" + BODY[:30],
        "sk-" + "short",
        "AK" + "IA" + "IOSFODNN7" + "EXAMPLE",
        KEY_HEADER,
        KEY_HEADER + "\n...\n" + KEY_FOOTER + "\n" + BODY[:64],
        "sha512-" + BODY[:10] + "AI" + "za" + BODY[:60] + "==",
    ],
)
def test_text_that_only_resembles_a_secret_is_accepted(text: str) -> None:
    """Placeholders, documented examples, bare headers and hashes are no findings."""
    assert _kinds(text) == []


@pytest.mark.parametrize("text", [MAIL, f"<{MAIL}>,", f"mailto:{MAIL}.", f"https://user:{MAIL}/path"])
def test_mail_addresses_are_found(text: str) -> None:
    """An address is found whatever punctuation surrounds it."""
    assert _kinds(text) == ["mail address"]


@pytest.mark.parametrize(
    "text",
    [
        _mail("jane", "example.com"),
        _mail("jane", "mail.example.org"),
        _mail("jane", "host.invalid"),
        _mail("jane", "a.test"),
        _mail("1+jane", "users.noreply.github.com"),
        _mail("noreply", "github.com"),
        _mail("git", "github.com") + ":owner/repo.git",
        "icon@2x.png",
        "actions/checkout@v4.1.0",
        "package@1.2.3-beta.next",
        "@pytest.mark.parametrize",
    ],
)
def test_allowed_addresses_and_lookalikes_are_accepted(text: str) -> None:
    """Reserved domains, GitHub noreply addresses, versions and file names are no findings."""
    assert _kinds(text) == []


def test_a_lookalike_of_an_allowed_domain_is_found() -> None:
    """Only the domain itself or its subdomains count as reserved."""
    assert _kinds(_mail("jane", "notexample.com")) == ["mail address"]
    assert _kinds(_mail("jane", "example.com.unlisted.dev")) == ["mail address"]
    assert _kinds(_mail("jane", "github.com")) == ["mail address"]


@pytest.mark.parametrize(
    "text",
    [
        _home(),
        _home(style="mac"),
        _home(style="windows"),
        _home(style="windows").replace("\\", "\\\\"),
        _home(style="windows").replace("\\", "/"),
        _home(style="windows").lower(),
        "file://" + _home() + "/x",
        '"line\\n' + _home() + '/x"',
        "/c" + _home(style="mac"),
        "/mnt/c" + _home(style="mac"),
        "\\\\wsl$\\Ubuntu\\ho" + "me\\jdoe",
        _home("\uae40\ucca0\uc218", "windows"),
        _home("jdoe.HOST-1", "windows"),
    ],
)
def test_home_paths_with_a_user_name_are_found(text: str) -> None:
    """Home paths of all three systems are found in their usual spellings."""
    assert _kinds(text) == ["home path with a user name"]


@pytest.mark.parametrize(
    "text",
    [
        *(
            _home(name)
            for name in ("user", "alice", "x", "runner", "<name>", "$USER", "{user}", "...", "[^/]+")
        ),
        *(_home(name, "mac") for name in ("runner", "Shared", "you")),
        *(_home(name, "windows") for name in ("runneradmin", "Public", "%USERNAME%", "me", "YourName")),
        "https://site.example" + _home("page"),
        "docs" + _home("page"),
        "GET /us" + "ers/jdoe",
    ],
)
def test_placeholders_runner_homes_and_urls_are_accepted(text: str) -> None:
    """Documented placeholders, the runner's own home and URL paths are no findings."""
    assert _kinds(text) == []


@pytest.mark.parametrize(
    "unit", ["a", "a.", "a@", "@", "sk-", "/ho" + "me/", "-----BEGIN ", "AI" + "za", "%41", "%41\n"]
)
def test_very_long_lines_are_scanned_quickly(unit: str) -> None:
    """The time stays linear for hostile long lines, and a value at the end is still found."""
    text = unit * (2_000_000 // len(unit)) + " " + GITHUB_TOKEN
    start = time.process_time()
    assert "GitHub token" in _kinds(text)
    assert time.process_time() - start < 20


def test_binary_and_utf16_contents_are_scanned() -> None:
    """Secrets inside binary data and UTF-16 text are found; random bytes give no finding."""
    noise = bytes(range(256)) * 4
    for data in (
        noise + GITHUB_TOKEN.encode() + noise,
        noise + GITHUB_TOKEN.encode("utf-16-le") + noise,
        ("\ufeff" + GITHUB_TOKEN).encode("utf-16-le"),
        ("\ufeff" + GITHUB_TOKEN).encode("utf-16-be"),
    ):
        assert [match.kind for match in CHECK.scan_blob(data)] == ["GitHub token"]
    assert CHECK.scan_blob(noise) == []


@pytest.mark.parametrize(
    "text",
    [
        "file:///C%3A" + _home(style="mac") + "/x",
        _home(style="windows").replace("\\", "%5C").replace(":", "%3A"),
        _home().replace("/", "%2F"),
        _home("%EC%95%88%EB%85%95"),
        "file://" + _home() + "/a%20b",
    ],
)
def test_percent_encoded_home_paths_are_found_once(text: str) -> None:
    """File URIs and other encoded paths are found, and only once when both forms match."""
    assert [(match.kind, match.line) for match in CHECK.scan_text(f"%41\n{text}\n")] == [
        ("home path with a user name", 2)
    ]
    placeholder = text.replace("jdoe", "user").replace("%EC%95%88%EB%85%95", "user")
    assert _kinds(placeholder) == []


def test_percent_encoded_mail_addresses_are_found_once() -> None:
    """The decoded address counts, so that an allowlist entry can match it."""
    for text in (MAIL.replace("@", "%40"), f"%3C{MAIL}%3E", f"%C3%A9 {MAIL}"):
        assert [match.value for match in CHECK.scan_text(text)] == [MAIL]


def test_matches_never_show_their_value() -> None:
    """The representation of a match, as in an assertion or a traceback, leaves the value out."""
    assert GITHUB_TOKEN not in repr(CHECK.scan_text(GITHUB_TOKEN))


# --- repositories -------------------------------------------------------------------------------


class Repo:
    """A temporary Git repository with a base commit by a known maintainer."""

    def __init__(self, root: Path) -> None:
        """Create the repository and its base commit."""
        self.root = root
        self.identity(TEAM_MAIL)
        if (root / ".git").exists():  # a copy of the shared template
            self.base = self.git("rev-parse", "HEAD")
            return
        self.git("init", "-q", "-b", "main")
        with (root / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write(
                "[core]\n\tautocrlf = false\n\thooksPath = no-hooks\n\tprotectNTFS = false\n"
                "[commit]\n\tgpgSign = false\n"
            )
        self.base = self.commit({"README.md": "# Repo\n"}, "base")

    def git(self, *args: str, stdin: bytes | None = None) -> str:
        """Run Git in the repository and return its output."""
        proc = subprocess.run(
            ["git", *args], cwd=self.root, env=self.env, input=stdin, check=True, capture_output=True
        )
        return proc.stdout.decode("utf-8").strip()

    def identity(self, mail: str, name: str = "Test") -> None:
        """Set the author and committer of the next commits."""
        self.env = os.environ | {
            f"GIT_{role}_{key}": value
            for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", name), ("EMAIL", mail))
        }

    def commit(self, files: dict[str, str | bytes | None], message: str = "change") -> str:
        """Write (or with `None` delete) files, commit them and return the commit."""
        for name, content in files.items():
            path = self.root / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode() if isinstance(content, str) else content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-F", "-", stdin=message.encode())
        return self.git("rev-parse", "HEAD")

    def commit_path(self, path: str, content: str = "x\n") -> str:
        """Commit a file whose name the local file system may not support."""
        blob = self.git("hash-object", "-w", "--stdin", stdin=content.encode())
        entry = f"100644 {blob}\t{path}".encode() + b"\0"
        self.git("update-index", "-z", "--index-info", stdin=entry)
        commit = self.git(
            "commit-tree", self.git("write-tree"), "-p", self.git("rev-parse", "HEAD"), "-m", "odd name"
        )
        self.git("update-ref", "HEAD", commit)
        return commit


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create the repository that every test copies, which is faster than creating each one."""
    return Repo(tmp_path_factory.mktemp("template")).root


@pytest.fixture
def repo(tmp_path: Path, template: Path) -> Repo:
    """Return a repository with one clean base commit."""
    return Repo(Path(shutil.copytree(template, tmp_path / "repo")))


def _run(
    repo: Repo, capsys: pytest.CaptureFixture[str], *args: str, event: dict[str, Any] | None = None
) -> tuple[int, str]:
    argv = ["--repo-root", str(repo.root), *args]
    if event is not None:
        path = repo.root.parent / "event.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        argv += ["--event-path", str(path)]
    code = CHECK.main(argv)
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def _event(repo: Repo, *, base: str | None = None, fork: bool = False) -> dict[str, Any]:
    head_repo = {"full_name": "outsider/repo" if fork else "owner/repo"}
    return {
        "pull_request": {
            "base": {"sha": base or repo.base, "repo": {"full_name": "owner/repo"}},
            "head": {"sha": repo.git("rev-parse", "HEAD"), "repo": head_repo},
        }
    }


def test_clean_pull_request_passes(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    """A pull request without private values passes, deletions included."""
    repo.commit({"a.txt": "hello\n"})
    repo.commit({"a.txt": None})
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 0, out
    assert "2 commit(s)" in out


def test_tracked_files_are_checked_without_a_pull_request(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """A manual run reports the file, line and kind, and never the value."""
    repo.commit({"notes/a.txt": f"one\ntwo {GITHUB_TOKEN}\n", "b.md": f"{MAIL}\n"})
    code, out = _run(repo, capsys)
    assert code == 1
    assert 'file "notes/a.txt" line 2: GitHub token' in out
    assert 'file "b.md" line 1: mail address' in out
    assert GITHUB_TOKEN not in out
    assert MAIL not in out


def test_value_added_and_removed_in_between_is_found(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    """A value that a later commit removes is still published, so it is reported."""
    leaked = repo.commit({"a.txt": f"x\n{GITHUB_TOKEN}\n"})
    repo.commit({"a.txt": "x\n"})
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    assert f'commit {leaked[:12]} file "a.txt" line 2: GitHub token' in out
    assert out.count("GitHub token") == 1
    assert GITHUB_TOKEN not in out


def test_values_that_the_base_already_has_are_not_blamed_on_a_commit(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only what a commit adds counts for it; the old line is reported for the file only."""
    base = repo.commit({"a.txt": f"{MAIL}\n"})
    repo.commit({"a.txt": f"{MAIL}\nmore\n"})
    _, out = _run(repo, capsys, event=_event(repo, base=base))
    assert 'file "a.txt" line 1: mail address' in out
    assert "commit " not in out.replace("commit(s)", "")


def test_a_value_added_by_a_merge_commit_is_found(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    """Content that only a merge commit brings in is reported, merged content is not."""
    repo.git("checkout", "-q", "-b", "topic")
    repo.commit({"topic.txt": "topic\n"})
    repo.git("checkout", "-q", "main")
    repo.commit({"main.txt": "main\n"})
    repo.git("merge", "-q", "--no-commit", "--no-ff", "topic")
    merge = repo.commit({"evil.txt": GITHUB_TOKEN}, "merge")
    repo.commit({"evil.txt": None})
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    assert f'commit {merge[:12]} file "evil.txt" line 1: GitHub token' in out


def test_message_and_file_names_are_checked_and_hidden(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """A value in a message or a file name is found, and the name is shown without it."""
    repo.commit({f"dir/{GITHUB_TOKEN}.txt": "x\n"}, f"subject\n\nfrom {_home()}/x")
    repo.commit({f"dir/{GITHUB_TOKEN}.txt": None})
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    assert "message line 3: home path with a user name" in out
    assert 'file "dir/<hidden 1>" name: GitHub token' in out
    assert GITHUB_TOKEN not in out
    assert _home() not in out


@pytest.mark.parametrize(
    "name", ["{}", "exports/{}.txt", "a/{}/b.txt", "old-{}_1.csv", "x/{}.json", "x/{}.tar.gz"]
)
@pytest.mark.parametrize(
    "value",
    [
        GITHUB_TOKEN,
        "sk-" + "ant-api03-" + BODY[:40],
        "sk-" + "proj-" + BODY[:40],
        "AK" + "IA" + "Q3EGRT5YHJ7KLM2N",
        "AI" + "za" + BODY[:35],
        "xox" + "b-123456789012-" + BODY[:24],
        MAIL,
        MAIL.replace("@", "%40"),
    ],
)
def test_values_in_file_names_are_found_and_hidden(name: str, value: str) -> None:
    """A value is found in any folder or file name, whatever surrounds it, and never shown."""
    path = name.format(value)
    assert len(CHECK.check_name(path)[0]) == 1
    shown = _shown(path)
    assert "<hidden 1>" in shown
    assert value not in shown


@pytest.mark.parametrize(
    "name",
    [
        "icon@2x.png",
        "icon@2x.dark.png",
        "icon@dark.png",
        "package@1.2.3.tgz",
        "app@latest.min.js",
        *(
            address + suffix
            for address in (
                _mail("1+jane", "users.noreply.github.com"),
                _mail("noreply", "github.com"),
                _mail("user", "sub.example.com"),
                _mail("user", "host.test"),
            )
            for suffix in ("", ".json", ".txt", ".md", ".tar.gz", "/a.json")
        ),
    ],
)
def test_ordinary_file_names_are_accepted(name: str) -> None:
    """Image densities, versions and allowed addresses in a name are no findings."""
    assert CHECK.check_name(f"exports/{name}")[0] == ()


def test_doubtful_names_are_hidden_without_a_finding() -> None:
    """Hiding goes further than finding, and ordinary names stay visible."""
    for name in ("a\\n" + "AK" + "IA" + "Q3EGRT5YHJ7KLM2N", MAIL + ".odd.json/a.txt", "x" + GITHUB_TOKEN):
        assert _shown(f"exports/{name}").startswith('"exports/<hidden 1>')
    assert _shown("docs/contributing.md") == '"docs/contributing.md"'


def test_home_path_across_folders_is_hidden() -> None:
    """A path that was copied with its folders is found over several parts and hidden as a whole."""
    path = "backup/c" + _home(style="mac") + "/notes.txt"
    assert CHECK.check_name(path)[0] == ("home path with a user name",)
    assert _shown(path) == '"' + "/".join(["<hidden 1>"] * 5) + '"'


def test_files_with_hidden_names_stay_apart(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    """Every file counts, and one file keeps its number for all its findings."""
    names = [f"dir/{_mail(f'jane{number}')}" for number in range(105)]
    repo.commit(dict.fromkeys(names, GITHUB_TOKEN))
    code, out = _run(repo, capsys)
    assert code == 1
    assert "210 finding(s)" in out
    assert "finding: 110 more, not shown" in out
    assert 'file "dir/<hidden 2>" name: mail address' in out
    assert 'file "dir/<hidden 2>" line 1: GitHub token' in out
    assert "jane" not in out


def test_whole_output_never_shows_a_value(
    repo: Repo, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Names, contents, messages and addresses with values, together with a content finding in each file."""
    keys = {
        "github": GITHUB_TOKEN,
        "openai": "sk-" + "proj-" + BODY[:40],
        "aws": "AK" + "IA" + "Q3EGRT5YHJ7KLM2N",
        "google": "AI" + "za" + BODY[:35],
        "slack": "xox" + "b-123456789012-" + BODY[:24],
        "mail": MAIL,
    }
    content = "\n".join([*keys.values(), _home(), PRIVATE_KEY])
    for path in [form.format(v) for v in keys.values() for form in ("exports/{}.json", "{}/a.txt")]:
        repo.commit_path(path, content)
    repo.identity(MAIL, name=MAIL)
    repo.commit_path("last.txt", content)
    message = f"{content}\n\nCo-authored-by: Jane <{MAIL}>"
    commit = repo.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", message)
    repo.git("update-ref", "HEAD", commit)
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    out += caplog.text
    for value in (*keys.values(), _home(), "jdoe", "jane.doe", BODY[:20]):
        assert value not in out
    for kind in ("GitHub token", "OpenAI key", "AWS key", "Google key", "Slack key", "mail address"):
        assert re.search(rf'file "exports/<hidden \d+>" name: {kind}', out)


def test_many_findings_are_counted_quickly_and_printed_up_to_a_limit(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """The time stays linear, the output is short, and the check still fails."""
    repo.commit({"a.txt": f"{MAIL}\n" * 20_000})
    start = time.process_time()
    code, out = _run(repo, capsys)
    assert time.process_time() - start < 3
    assert code == 1
    assert out.count("finding: file") == CHECK.PRINT_LIMIT
    assert f"finding: {20_000 - CHECK.PRINT_LIMIT} more, not shown" in out
    assert "20000 private or secret value(s) found" in out


def test_odd_file_names_cannot_forge_output(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    """Line breaks, quotes and workflow commands in a file name stay inside one escaped string."""
    name = 'a"b\n::warning::x\t##[error]y \u00e9.txt'
    repo.commit_path(name, GITHUB_TOKEN)
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    assert "GitHub token" in out
    assert "::warning::" not in out
    assert "##[" not in out
    commands = [line for line in out.splitlines() if line.lstrip().startswith("::")]
    assert len(commands) == 1  # the check's own summary
    assert commands[0].startswith("::error::2 private or secret value(s) found.")
    shown = next(line for line in out.splitlines() if "GitHub token" in line and "line 1" in line)
    assert json.loads(shown[shown.index('"') : shown.rindex('"') + 1]) == name


def test_unknown_commit_mail_fails_inside_the_repository(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """A team commit with an address the base history does not have is reported."""
    repo.commit({"a.txt": "a\n"})
    assert _run(repo, capsys, event=_event(repo))[0] == 0
    repo.identity(MAIL)
    repo.commit({"b.txt": "b\n"}, f"subject\n\nCo-authored-by: Jane <{MAIL}>")
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    assert "author: commit mail address" in out
    assert "committer: commit mail address" in out
    assert "message line 3: commit mail address" in out
    assert MAIL not in out


def test_commit_mail_without_a_domain_fails_inside_the_repository(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """An address Git made from the user and computer name is reported too."""
    repo.identity(_mail("jane", "DESKTOP-1"))
    repo.commit({"b.txt": "b\n"})
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    assert "author: commit mail address" in out


@pytest.mark.parametrize("deleted_fork", [False, True])
def test_outside_contributors_use_their_own_address(
    repo: Repo, capsys: pytest.CaptureFixture[str], deleted_fork: bool
) -> None:
    """Commit addresses of a fork are only noted, but the same address in a file fails."""
    repo.identity(MAIL)
    repo.commit({"b.txt": "b\n"}, f"subject\n\nSigned-off-by: Jane <{MAIL}>")
    event = _event(repo, fork=True)
    if deleted_fork:
        event["pull_request"]["head"]["repo"] = None
    code, out = _run(repo, capsys, event=event)
    assert code == 0, out
    assert "note: " in out
    assert MAIL not in out

    repo.commit({"c.txt": MAIL})
    assert _run(repo, capsys, event=_event(repo, fork=True))[0] == 1


@pytest.mark.parametrize("which", ["base", "head"])
def test_missing_commit_fails_with_a_clear_message(
    repo: Repo, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    """A base or head that is not in the checkout is an error, not a pass."""
    repo.commit({"a.txt": "a\n"})
    event = _event(repo)
    event["pull_request"][which]["sha"] = "0123456789" * 4
    code, out = _run(repo, capsys, event=event)
    assert code == 2
    assert f"the {which} commit is not in this checkout" in out
    assert "fetch-depth: 0" in out


@pytest.mark.parametrize("sha", ["", "--all", "$(id)", None])
def test_invalid_event_fails(repo: Repo, capsys: pytest.CaptureFixture[str], sha: str | None) -> None:
    """An event without a valid commit ID never reaches Git."""
    event = _event(repo)
    event["pull_request"]["base"]["sha"] = sha
    code, out = _run(repo, capsys, event=event)
    assert code == 2
    assert "no valid base commit" in out


def test_pull_request_run_without_an_event_file_fails(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a pull request a missing event payload is an error, not a check of the files only."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(repo.root / "missing.json"))
    code, out = _run(repo, capsys)
    assert code == 2
    assert "::error::" in out


def test_shallow_checkout_fails(repo: Repo, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """A shallow checkout can hide commits, so checking commits in it is an error."""
    repo.commit({"a.txt": "a\n"})
    shallow = tmp_path / "shallow"
    repo.git("clone", "-q", "--depth", "1", repo.root.as_uri(), str(shallow))
    code = CHECK.main(["--repo-root", str(shallow), "--history"])
    assert code == 2
    assert "shallow" in capsys.readouterr().err


def test_commits_merged_from_a_newer_base_are_left_out(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """With GitHub's test merge checked out, commits of the current base are not the pull request's."""
    repo.git("checkout", "-q", "-b", "topic")
    repo.commit({"topic.txt": "topic\n"})
    repo.git("checkout", "-q", "main")
    repo.identity(MAIL)
    repo.commit({"main.txt": "main\n"})
    repo.identity(TEAM_MAIL)
    repo.git("checkout", "-q", "topic")
    repo.git("merge", "-q", "--no-edit", "main")
    event = _event(repo)  # its base is still the first commit
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "--no-edit", "topic")
    code, out = _run(repo, capsys, event=event)
    assert code == 0, out
    assert "2 commit(s)" in out


def test_history_and_local_base_modes(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    """`--base` checks the commits after it and `--history` checks every commit."""
    base = repo.commit({"a.txt": GITHUB_TOKEN})
    base = repo.commit({"a.txt": None})
    assert _run(repo, capsys, "--base", base)[0] == 0
    code, out = _run(repo, capsys, "--history")
    assert code == 1
    assert "GitHub token" in out
    assert "author: commit mail address" in out


# --- allowlist and workflow ---------------------------------------------------------------------


def _allowlist(**entry: object) -> str:
    return "[[address]]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in entry.items())


def test_allowlisted_address_is_accepted_only_in_its_files(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry covers its files and the allowlist itself, nothing else."""
    allowlist = _allowlist(address=MAIL, paths=["LICENSES/x.txt"], reason="Licence text.")
    files: dict[str, str | bytes | None] = {CHECK.ALLOWLIST: allowlist, "LICENSES/x.txt": MAIL}
    repo.commit(files)
    assert _run(repo, capsys, event=_event(repo))[0] == 0
    repo.commit({"other.txt": MAIL})
    code, out = _run(repo, capsys, event=_event(repo))
    assert code == 1
    assert '"other.txt"' in out
    assert "LICENSES" not in out


@pytest.mark.parametrize(
    "entry",
    [
        {"address": MAIL, "paths": ["a"]},
        {"address": MAIL, "paths": ["a"], "reason": " "},
        {"address": MAIL, "paths": [], "reason": "r"},
        {"address": "*", "paths": ["a"], "reason": "r"},
    ],
)
def test_incomplete_allowlist_entry_fails(
    repo: Repo, capsys: pytest.CaptureFixture[str], entry: dict[str, object]
) -> None:
    """An entry without an address, files or a reason is an error that does not show the address."""
    repo.commit({CHECK.ALLOWLIST: _allowlist(**entry)})
    code, out = _run(repo, capsys)
    assert code == 2
    assert "allowlist entry 1" in out
    assert MAIL not in out


@pytest.mark.parametrize("value", ["[42]", '["text"]', "[[]]", "42"])
def test_plain_value_as_allowlist_entry_fails(
    repo: Repo, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    """A value where a table belongs is a clear error, not an exception."""
    repo.commit({CHECK.ALLOWLIST: f"address = {value}\n"})
    code, out = _run(repo, capsys)
    assert code == 2
    assert "allowlist" in out
    assert "[[address]]" in out


def test_ci_runs_the_check_for_every_pull_request_and_manual_run() -> None:
    """The step sits in the unfiltered `changes` job, before the filter and without expressions."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    job = text.split("\n  changes:\n")[1].split("\n  uv-lock:\n")[0]
    condition = "github.event_name != 'schedule' || github.event.repository.private == false"
    assert f"    if: ${{{{ {condition} }}}}\n" in job
    assert "needs:" not in job
    assert "fetch-depth: 0" in job
    steps = job.split("      - name: ")
    step = next(part for part in steps if "check-private-values.py" in part)
    assert step.splitlines()[1:] == ["        run: python .github/scripts/check-private-values.py"]
    assert job.index("check-private-values.py") < job.index("ci-changes.py")
    assert "\n  pull_request:\n  schedule:\n" in text  # no paths or branches filter
    # The one job that runs after failed jobs must not start when this check stops the run.
    coverage = text.split("\n  core-windows-coverage:\n")[1].split("runs-on:")[0]
    assert "!cancelled() && needs.changes.result == 'success' && (" in coverage
