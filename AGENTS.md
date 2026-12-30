# KomaDirector — Repository Guide and Architecture Rules

This document is the hub for KomaDirector. Find the area you are working on in the table below, then read that directory's `AGENTS.md` (the spoke) before making changes.

## Architecture principles

1. **The core does not know about AI.** The core handles projects, the job queue, run records, and plugin management. No specific model or service name may appear in core processing logic (beyond the small list of app-managed connection/secret names in `core/src/komadirector/connections.py`). The assistant speaks only the generic Agent Client Protocol (ACP) and MCP; workflow-pack editing talks to editable plugins only through the generic `WorkflowEditable` protocol (`core/src/komadirector/plugins/workflow.py`), while ComfyUI specifics stay in `plugins/comfyui/`.
2. **Every AI and processing feature is a plugin.** Roles: `segment`, `preprocess`, `prompt`, `generate`, `motion`, `evaluate`, `render`, `upscale`. The shared contract is in `plugins/AGENTS.md`.
3. **The UI calls only the core API.** The UI never calls an AI or a plugin directly.
4. **Never send image bytes over IPC.** The UI reads only visible images, at the size it needs, through the core's size-aware image endpoint (`GET /img/...`).
5. **Project files use relative paths and carry a format version.** A project must still open after its folder is moved.
6. **Every generation and render is recorded reproducibly:** plugin ID and version, settings, seed, inputs, elapsed time, and workflow snapshot hashes/revisions when using an edited workflow pack.
7. **App-managed secrets (API keys, tokens) are never stored in project files, app settings, or the repository.** The Electron shell stores them locally in `secrets.json` encrypted with Electron `safeStorage` (`app/shell-electron/src/secrets.ts`) and hands them to the core in memory via `PUT /runtime/env`, where the core applies them to its process `os.environ` (`connections.py`); real environment variables set at launch win over stored values.
8. **No hand-written JavaScript.** Everything that runs on Node, Electron, or in the browser — including scripts and inline `node -e` helpers — is strict TypeScript (`.ts`, `.tsx`, `.mts`, `strict: true`). Only compiler/bundler output may be `.js` and is never committed.

## Support scope

- **Platforms:** See [`docs/supported-platforms.md`](docs/supported-platforms.md) (single source of truth for OS, architecture, browser, and plugin hardware support).
- **Save as & copy targets:** Targets for Save as (and similar project copy operations) are **local drives only** (plain UNC paths and mapped network drives are refused). Network drives are deferred as future work (`#14`).
- **Save as behaviour:** Save as **copies only** and never deletes or moves the original untitled folder; after saving it marks the original as saved (`.komadirector-saved.json`) so future launches skip it (recovery, restore, and dismiss UI is tracked in `#13`).
- **Cut count limit:** **500-cut soft limit** (`CUT_SOFT_LIMIT = 500`). Exceeding 500 cuts warns the user and never blocks or refuses imports.
- **LLM & ComfyUI node graphs:** The assistant / LLM **can edit ComfyUI node graphs** as validated, user-approved, project-local workflow packs (`<project>/workflows/`) through the generic `WorkflowEditable` protocol; ComfyUI specifics stay in `plugins/comfyui/`.
- **Out of scope / deferred:** Public hosted SaaS service; audio and subtitle tracks (`FR-18`, deferred); infringement-oriented features (comic-site scraping, watermark/signature removal); bundling model weights or GPL programs (ComfyUI, GPL `ffmpeg`).
- **Handling review findings:** Fix **regressions** and defects in the **ordinary user flow** covered by a PR within that PR. File rare edge cases as future work issues (e.g. `#15`). Never expand the support scope solely in response to a review comment.
- **Working rules:** Add or update CI checks for every new package or test command. Agents do not commit or push changes without explicit authorization.

## Private and secret values

- **Never put these anywhere in the project** (files, commits, branch names, issues, pull requests, logs, screenshots): secret keys and tokens; private mail addresses; names, addresses or hosts of an employer or a customer; paths that contain a user name.
- **Check before a push.** A pushed value counts as leaked, even if a later commit removes it; a secret must then be replaced.
- Write repository text in English.
- How to check, and which placeholders to use: [`docs/contributing.md`](docs/contributing.md#private-and-secret-values).

## Directory map

| Folder | Purpose | Owns | Does not own | Details |
|---|---|---|---|---|
| `app/` | Desktop shell, React UI, and TypeScript packages | Electron shell, shell contract & mock, React UI, typed core client, timeline frame drawing, WebCodecs render runtime | Direct AI/plugin execution, project-file I/O, image/thumbnail serving | [`app/AGENTS.md`](app/AGENTS.md) |
| `core/` | Python core sidecar | Project model/migrations, image & thumbnail serving, job queue, run records & cache, plugin manager/runners, local HTTP/WS API, ACP/MCP assistant, sidecar bundle | Model/service-specific AI code, ComfyUI graph semantics, UI state | [`core/AGENTS.md`](core/AGENTS.md) |
| `plugins/` | Plugin contract reference and plugin packages | Built-in (`builtin`, `gemini`, `comfyui`, `webcodecs`), opt-in (`acp`, `waifu2x`), and test (`fake`) plugins | Direct project-file I/O, core job queue, bundled weights or GPL binaries | [`plugins/AGENTS.md`](plugins/AGENTS.md) |
| `docs/` | Specifications, design records, and guides | Requirements, plan, status, format/authoring/logging/release/contributing guides, design, wireframes, demo images, MkDocs hooks | Runtime product code, committed generated site/API outputs | [`docs/AGENTS.md`](docs/AGENTS.md) |
| `examples/` | Third-party example plugins | Minimal installable example packages (`examples/plugins/generate-tint`, `examples/plugins/evaluate-contrast`) and sample manifests (MIT License) | Default bundled plugins or core runtime | [`examples/README.md`](examples/README.md), [`docs/plugin-authoring.md`](docs/plugin-authoring.md) |
| `.github/` | CI, release, and repo automation | Workflows (`workflows/`: `ci.yml`, `release.yml`, `demos.yml`), CI/doc/audit scripts (`scripts/`), dependency audit allowlist (`audit/`), private value allowlist (`private-values/`) | Application or core runtime logic | [`.github/workflows/AGENTS.md`](.github/workflows/AGENTS.md), [`docs/contributing.md`](docs/contributing.md) |

## Reading order
1. This file (architecture principles, support scope, and directory map)
2. [Project status](docs/status.md) for the project-wide view
3. The spoke `AGENTS.md` for the area you are working in

## Boundary rules (coupling between spokes)

```text
app (UI + shell)
  │  local HTTP/WebSocket API (images included) only
  ▼
core (the core)
  │  plugin contract (Plugin protocol) only
  ▼
plugins (AI and processing implementations)
```

- `app` → `core`: public API only. `app` never imports Python code or runs plugins directly.
- `core` → `plugins`: contract only. No specific plugin IDs, model names or service addresses in `core`.
- `plugins` → `core`: use only contract types (`Job`, `Result`, `Progress`, settings schema), with narrow explicit exceptions for shared logging (`komadirector.logs`) and credential scrubbing (`komadirector.connections.SECRET_ENV`). Plugins never read or write project files directly.
- Image data: exchanged as file paths and through the core's image endpoint. Never send large byte arrays in API bodies or over IPC.
- When a contract has a breaking change (API, plugin contract, shell contract), bump its version and record it in `docs/plan.md`. Purely additive changes to those contracts (such as new optional capabilities, additive fields, or additive shell commands) do not require a version bump. **`project.json` is an exception:** `core/src/komadirector/project/model.py` rejects unknown fields, so any new field (even optional) requires bumping `CURRENT_VERSION` and adding a migration (`core/AGENTS.md`).
- **Logging:** new or changed code adds logs following [`docs/logging.md`](docs/logging.md) (lifecycle points and failure categories; never secret values; raw outside text such as child output or response bodies only in records marked raw, written in diagnostic mode).
- **Doc comments:** add doc comments to public functions, classes and exports you add or change ([`docs/contributing.md`](docs/contributing.md); Google docstrings in Python via ruff `D`, TSDoc/JSDoc on exported TypeScript declarations via `eslint-plugin-jsdoc`, enforced on new or changed public symbols only).

## Spoke status

| Spoke | Current status |
|---|---|
| `docs/` | [Planning and measurements](docs/status.md#planning-and-measurements) |
| `core/` | [Core](docs/status.md#core) |
| `plugins/` | [Plugins](docs/status.md#plugins) |
| `app/` | [Desktop app](docs/status.md#desktop-app) |
| `.github/workflows/` | [Continuous integration](docs/status.md#continuous-integration) |
