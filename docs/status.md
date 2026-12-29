# Project status

Overview of what is available on `main` and what is in progress. See the [plan](plan.md) for architecture and decisions, and the [issue tracker](https://github.com/KomaDirectorDev/komadirector/issues) for open work.

## Planning and measurements

- Electron is the desktop shell, kept behind `@komadirector/shell-contract` so a future Tauri shell remains possible. The Apple Silicon benchmark is tracked in `#1`.
- The key-loop workflow in Fill is implemented; comparing author-chosen keys against direct image-to-video remains an open question ([plan](plan.md)).

## Core

- The Python sidecar handles projects, thumbnails, jobs and runs, plugin management, the local API, and the ACP assistant. Project editing includes the gap tree, storyboard import, page splits, timeline editing, and export.
- The Windows sidecar bundle is verified. The Arrange cut warning starts above 500 cuts (`CUT_SOFT_LIMIT = 500`); projects can still accept more cuts.

## Plugins

- Fake plugins cover the contract roles. Built-ins provide segmentation, bubble removal, and template prompts. Gemini and ComfyUI implementations are present, and optional ACP plugins can draft prompts through the user's agent.
- WebCodecs (`render.webcodecs`) is the default desktop renderer and supports stills and clips. The opt-in clip upscaler is `upscale.waifu2x-cunet` (`waifu2x-ncnn-vulkan`, downloaded separately under its MIT licence).

## Desktop app

- Arrange, Fill, Timeline, and the assistant are available through the Electron shell. Timeline supports preview and export, including clips.
- The unsigned Windows installer can be built and smoke-tested locally. macOS is a target platform without an installer yet. Signing, notarisation, and public auto-update verification (`#2`) are pending. See the [release guide](release.md).

## Continuous integration

`ci.yml` runs on GitHub-hosted runners (`ubuntu-latest`, `windows-latest`, and `macos-latest` nightly once public or by manual opt-in). Pull requests run path-filtered checks with Chromium UI e2e (never macOS); nightly runs (public repos only) and manual opt-in runs execute the full suite including WebKit, Electron, Windows packaging (`--compositing=cpu`), and the dependency audit. See [`.github/workflows/AGENTS.md`](../.github/workflows/AGENTS.md), [CI documentation checks](contributing.md#ci-documentation-checks), [app tests](../app/AGENTS.md#tests), and [core coverage floor](../core/AGENTS.md#coverage-floor).
