# KomaDirector Documentation

**You direct. AI draws the in-betweens.**

KomaDirector is a local-first desktop tool for arranging cuts, generating in-between images with swappable plugins, choosing keyframes, and assembling cuts and clips on a timeline into video.

## Guides

- [Project status](status.md) — snapshot of what is available on `main` and what is in progress.
- [Requirements](requirements.md) — functional and non-functional requirements specification.
- [Development plan](plan.md) — architecture, plugin roles, data format, technical decisions, and open questions.
- [Project format](project-format.md) — movable project folder layout and `project.json` specification.
- [Plugin authoring](plugin-authoring.md) — contract v2, plugin roles, settings, runners, wire protocols, and testing.
- [Logging](logging.md) — application log files, redaction, diagnostic mode, and logging rules.
- [Release guide](release.md) — building, signing, notarising, and updating desktop installers.
- [Contributing & Docs](contributing.md) — docstring and TSDoc conventions, changed-files doc lint, and building this site locally.

## API Reference

These pages are generated when the documentation site is built (see [Contributing & Docs](contributing.md)); the links work only there, not in the repository.

- [Core API](api/core/index.md) — Python sidecar (`komadirector`: projects, job queue, runs, plugin manager, local HTTP/WebSocket API, assistant).
- [Plugin API](api/plugins/index.md) — Built-in and opt-in Python plugins (`acp`, `builtin`, `comfyui`, `fake`, `gemini`, `waifu2x`, `webcodecs`).
- [App API](api/app/index.md) — TypeScript desktop app packages (`core-client`, `shell-contract`, `shell-mock`, `shell-electron`, `timeline-frame`, `render-webcodecs`, `ui`).
