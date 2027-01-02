# `.github/workflows/` — CI Strategy

All continuous integration runs exclusively on **GitHub-hosted runners** (`ubuntu-latest`, `windows-latest`, `macos-latest`).

## Workflows

| Workflow | Trigger | Purpose |
|---|---|---|
| [`ci.yml`](ci.yml) | Pull requests, nightly (`18:00 UTC`, public repos only), manual (`workflow_dispatch`) | Path-filtered PR checks (Linux and Windows, never macOS); all scheduled suites nightly once public; selectable parts by hand |
| [`release.yml`](release.yml) | Manual (`workflow_dispatch`) only | Builds Windows NSIS installer (unsigned by default, or signed from `main` in the protected `release` environment) and uploads workflow artifacts; publishes nothing automatically. macOS has no installer yet and cannot be selected |
| [`demos.yml`](demos.yml) | Manual (`workflow_dispatch`) only | Records feature demo videos of the desktop app (`app/shell-electron/scripts/record-demos.mts`) and uploads them as workflow artifacts |

## What runs when (`ci.yml`)

- **Concurrency:** `ci-${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}` with `cancel-in-progress: true`, stopping outdated runs on new pushes.
- **Private-repo minute guard:** Scheduled (`schedule`) nightly runs are skipped while `github.event.repository.private == true`. Pull requests never start macOS runners.
- **Manual dispatch inputs:** `workflow_dispatch` provides boolean toggles for `uv_lock`, `core`, `app`, `docs` (default `true`) and `electron`, `webkit`, `macos`, `installer`, `audit` (default `false`). Enabling `electron`, `webkit`, or `installer` implicitly runs the `app` job.
- **Private and secret values:** The first check of the `changes` job runs [`.github/scripts/check-private-values.py`](../scripts/check-private-values.py) on every pull request, manual run and nightly run, whatever files changed. That job is the cheapest Linux job, is never filtered and already fetches the full history. The check covers the tracked files and, on pull requests, every commit the pull request adds; a finding (or a missing base commit) fails the job and stops the jobs that depend on it. It guards against accidents only: a pull request can change the script, its allowlist and this workflow, so review such changes closely. Rules, allowed values and the allowlist (`.github/private-values/allowlist.toml`): [`docs/contributing.md`](../../docs/contributing.md#private-and-secret-values).
- **Path filtering:** The `changes` job runs [`.github/scripts/ci-changes.py`](../scripts/ci-changes.py) to compute which PR-eligible jobs and steps (`core`, `app`, `site`, `docs`, `bundle`, `ui`, `e2e`, `uv_lock`) a pull request needs. Any detection error fails safe and enables the full PR-eligible set.
  - **Core / plugins / lockfile (`uv-lock`, `core-linux`, `core-linux-coverage`, `core-windows`, `core-windows-coverage`, `core`):** `uv sync --locked`, `ruff check`, `ruff format --check`, `mypy`, single-process `pytest --cov` (`core-linux` and `core-windows` each split the test files across two single-process jobs via `.github/scripts/split-core-tests.py` and upload raw coverage data. `core-linux-coverage` and `core-windows-coverage` check it half by half (`.github/scripts/check-coverage-halves.py`), combine the halves of their system to enforce the coverage floor and `check_approval_coverage.py`, and fail if either half failed or is missing. `core` runs all tests in one job on nightly/manual macOS only), example plugin checks, and the Windows core bundle smoke test.
  - **App (`app`):** `npm run lint`, `npm run typecheck`, `npm run build`, `npm run test:coverage` (unit tests with coverage floors), UI end-to-end tests in **Chromium** (`KOMADIRECTOR_BROWSERS=chromium`), and `core-client` end-to-end tests when affected. Electron-only test changes run ordinary app checks on PR; Electron suites run nightly (public) or via manual `electron: true`.
  - **Doc comments (`doc-comments`):** PR-only check running `.github/scripts/check-doc-comments.py` on new or changed public Python and TypeScript symbols.
  - **Documentation site (`docs`):** `npm run docs` (TypeDoc) and `mkdocs build --strict`.
- **Nightly (once public) and manual opt-in:** Adds **WebKit** UI end-to-end tests (`KOMADIRECTOR_BROWSERS=chromium,webkit`), **Electron** suites (`shell-electron` and `render-webcodecs`), **macOS** runners, the Windows unpacked app smoke test (`--compositing=cpu`), and the dependency **audit** (`.github/scripts/audit.py`).

## Security invariants

1. **Hosted runners only:** Never target private or local runners in any workflow.
2. **Least-privilege token:** Every workflow sets `permissions: { contents: read }`, and every checkout sets `persist-credentials: false`.
3. **SHA-pinned actions:** Every third-party `uses:` references a full 40-character commit SHA (with the version tag in a trailing comment).
4. **No `pull_request_target`:** Pull requests run strictly under `pull_request` with no access to repository secrets.
5. **Release signing isolation:** `release.yml` is `workflow_dispatch` only; unsigned builds receive no secrets, and signed builds run only on `refs/heads/main` inside the protected `release` environment.
6. **Untrusted text stays data:** Titles, branch names, file names, messages and addresses from a pull request never appear in a `${{ }}` expression inside `run:` or in a shell command. Scripts read them from the event file or from Git, pass them on as separate arguments, and escape them before printing.

## Tests

- `core/tests/test_ci_changes.py` verifies the path-filter rules in `.github/scripts/ci-changes.py` and the security/structure invariants of `.github/workflows/ci.yml` and `.github/workflows/release.yml`.
- `core/tests/test_private_values.py` verifies the private value check and that its step always runs.
- `app/test/ci-filter.test.ts` verifies the TypeScript package import boundaries that the path filter relies on.
