# Contributing & Documentation

KomaDirector builds a single MkDocs Material site from the guides in `docs/`, Python docstrings in `core/` and `plugins/` (via `mkdocstrings`), and TypeScript declarations in `app/` (via TypeDoc and `typedoc-plugin-markdown`).

## Doc-comment policy

- **New or changed public symbols get doc comments.** Every public Python module (when newly added or its module docstring is edited), class, method, and function in `core/src/` or `plugins/*/src/` and every exported TypeScript declaration in `app/*/src/` (excluding `app/core-client/src/generated/`) that you add or modify must carry a doc comment.
- **Changed public symbols only.** Pull requests compare base vs head AST declarations (a change to a symbol's signature, body, or doc comment counts). Untouched sibling declarations in an edited file and private docstrings (`_*` in Python, non-exported or `private`/`protected` items in TypeScript) are never flagged. Do not sweep untouched files just to fill older gaps.
- **No inline bypasses.** Inline suppressions (`# noqa: D...`, blanket `# noqa`, and `eslint-disable` for `jsdoc` rules) are disabled and flagged by the doc-comment checker.
- **Keep docs concise and accurate.** Describe what the symbol does, its parameters and return values when non-obvious, and important invariants or error conditions. Never copy secrets or raw internal paths into doc comments or logs (see [Logging](logging.md)).

### Python docstrings (Google style)

Use [Google docstring style](https://google.github.io/styleguide/pyguide.html#38-comments-and-docstrings). Ruff enforces pydocstyle (`D` with `convention = "google"`, `--ignore-noqa`) on new or changed public symbols under `core/src/` and `plugins/*/src/`. Package initialization files (`__init__.py`, `D104`), magic methods (`D105`), and `__init__` methods (`D107`, document constructor parameters on the class instead) are exempt.

```python
"""Manage project-relative cut imports and validation."""

from pathlib import Path


def load_cut_metadata(cut_path: Path) -> dict[str, int]:
    """Read width and height metadata for a cut image.

    Args:
        cut_path: Path to an existing PNG, JPEG, or WebP file inside the project.

    Returns:
        Mapping with ``width`` and ``height`` in pixels.

    Raises:
        ValueError: If the image format is unsupported.
    """
    ...
```

### TypeScript TSDoc / JSDoc

Use standard `/** ... */` doc comments on all exported declarations under `app/*/src/` (excluding `app/core-client/src/generated/`): exported functions, default-exported functions, exported classes and their public methods/accessors, exported and default-exported interfaces, type aliases, enums, exported constants/arrow functions, and declarations exported via a later `export { ... }` or `export default Name` statement. Type annotations belong in TypeScript, not in JSDoc `{type}` braces. `app/scripts/check-ts-docs.mts` together with `app/eslint.docs.config.ts` (`eslint-plugin-jsdoc` with `publicOnly: true` and `noInlineConfig: true`) enforces this on new or changed exported symbols.

```ts
/** Configuration options for connecting to the local core sidecar. */
export interface CoreConnectionOptions {
  baseUrl: string;
  token: string;
}

/**
 * Create a typed HTTP and WebSocket client for the local core API.
 *
 * @param options - Connection endpoint and per-launch bearer token.
 * @returns Configured core client instance.
 */
export function createCoreClient(options: CoreConnectionOptions): CoreClient {
  ...
}
```

## Building the documentation site locally

1. **Generate the TypeScript App API markdown** (requires Node `>=24.15.0` on Node 24.x for the JSDoc lint tooling, and `npm ci` in `app/`):

   ```sh
   cd app
   npm run docs
   cd ..
   ```

   This runs TypeDoc with `typedoc-plugin-markdown` (failing on link warnings) and writes generated markdown into `docs/api/app/` (gitignored).

2. **Install the pinned Python docs environment** (verified for **Python 3.12**, no `uv` required; wheel hashes in `docs/requirements.txt` cover CPython 3.12 on Windows, Linux, and macOS, not Python 3.14):

   ```sh
   python -m venv .venv-docs
   .venv-docs/Scripts/python -m pip install --require-hashes --no-deps --only-binary=:all: -r docs/requirements.txt
   ```

   (On macOS/Linux, use `.venv-docs/bin/python`.)

3. **Build or preview the site with strict reference checking:**

   ```sh
   .venv-docs/Scripts/python -m mkdocs build --strict
   # Or serve locally with live reload:
   .venv-docs/Scripts/python -m mkdocs serve
   ```

   The built HTML site is written to `site/` (gitignored). Broken internal links, anchors, or missing repository link targets fail `--strict`.

## Running the changed-symbols doc-comment check locally

Check new or changed public symbols relative to `origin/main` (falls back to `main`, or pass `--base <ref>` / `--base empty` for a root commit; non-ASCII paths, renames, and deletes are handled with `git diff --name-status -M -z`):

```sh
.venv-docs/Scripts/python .github/scripts/check-doc-comments.py --base origin/main
# Check a root commit with no parent:
.venv-docs/Scripts/python .github/scripts/check-doc-comments.py --base empty
# Check specific files against a base ref (or omit --base to check all public symbols in those files):
.venv-docs/Scripts/python .github/scripts/check-doc-comments.py --base origin/main --files core/src/komadirector/logs.py app/core-client/src/client.ts
```

## Private and secret values

Never put these in files, commits, branch names, issues, pull requests, logs or screenshots:

- secret keys and tokens;
- private mail addresses;
- names, addresses or hosts of an employer or a customer;
- paths that contain a user name.

Check before a push. A pushed value counts as leaked, even if a later commit removes it, and a secret must then be replaced. Repository text is in English.

```sh
# The files of the current commit, and every commit after origin/main:
python .github/scripts/check-private-values.py --base origin/main
# The same, when you contribute from a fork:
python .github/scripts/check-private-values.py --base origin/main --fork
```

The script needs Python 3.12 or later and nothing else. CI runs it on every pull request and manual run. It finds common key formats, mail addresses and home paths, and prints the place and kind only. It cannot recognize names, hosts or the contents of screenshots, so check those yourself. It guards against accidents only: a pull request can change the script, its allowlist and the workflow that runs it, so reviewers look closely at changes to them.

- **In examples and tests** use the domains `example.com`, `example.org`, `example.net` or a name ending in `.example`, `.invalid`, `.test` or `.localhost`. In home paths use `user`, `username`, `name`, `me`, `you`, `yourname`, `someone`, `example`, `alice`, `bob`, a single letter, or a form such as `<name>`. Build values that look like a secret at run time.
- **Commit addresses:** your commit address becomes public. A [GitHub noreply address](https://docs.github.com/en/account-and-profile/setting-up-and-managing-your-personal-account-on-github/managing-email-preferences/setting-your-commit-email-address) keeps it private. In a pull request from a fork the address is your own choice, so the check only notes it. In a pull request from this repository it must be a noreply address or one that the base history already has, which catches a commit made with the wrong Git identity. The same applies to trailers such as `Co-authored-by:`.
- **Exceptions:** only an address that a third-party licence text or package metadata must keep goes into `.github/private-values/allowlist.toml`, with its files and a reason. For any other false positive, make the pattern better.

## CI documentation checks

`.github/workflows/ci.yml` runs on GitHub-hosted runners (`ubuntu-latest`):

- **Doc comments (`doc-comments`):** PR-only check running `.github/scripts/check-doc-comments.py` on pull requests that modify core, plugin, or app source files.
- **Documentation site (`docs`):** Runs `npm run docs` (TypeDoc) and `mkdocs build --strict` when documentation pages, configuration, or docs tooling change, and on nightly (public) or manual runs.
- **Path filtering:** `.github/scripts/ci-changes.py` maps changed paths to PR-eligible jobs and steps (tested in `core/tests/test_ci_changes.py` and `app/test/ci-filter.test.ts`). Any detection error fails safe and enables the full PR-eligible set.
