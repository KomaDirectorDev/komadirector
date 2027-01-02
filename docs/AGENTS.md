# `docs/` — Specifications, plan, and design documents

## Responsibilities
- Product requirements, development plan, project format, plugin authoring, logging, release, contributing, and supported-platform guides.
- Design documents under `docs/design/`, UI wireframes under `docs/wireframes/`, demo artwork under `docs/demo/`, and MkDocs build hooks (`docs/hooks.py`).

## Layout

| Path | Contents |
|---|---|
| `docs/index.md` | Documentation site landing page |
| `docs/status.md` | High-level project status and pointers to active work |
| `docs/requirements.md` | Functional, non-functional, contract, and compliance requirements |
| `docs/plan.md` | Product scope, architecture, plugin roles (8 roles), data format, technology choices, and open questions |
| `docs/supported-platforms.md` | Single source of truth for supported OS, architecture, browser, and plugin hardware |
| `docs/project-format.md` | Movable project folder layout and `project.json` v11 schema |
| `docs/plugin-authoring.md` | Plugin contract v2, roles, settings, runners, wire protocols, and testing |
| `docs/logging.md` | Application log files, redaction, diagnostic mode, and logging rules |
| `docs/release.md` | Building, signing, FFmpeg corresponding source, and auto-update |
| `docs/contributing.md` | Doc-comment policy, MkDocs Material site build, and CI documentation checks |
| `docs/design/` | Current architecture designs (`project-opening.md`, `project-opening-queue.md`, `cut-undo.md`) |
| `docs/wireframes/` | Low-fidelity HTML wireframes and rendered PNGs (excluded from MkDocs site) |
| `docs/demo/` | AI-generated demo image shown in `README.md` |

## Rules
- Documentation is written in English.
- Keep `docs/plan.md`, `docs/supported-platforms.md`, and the relevant spoke `AGENTS.md` in sync when a design or platform rule changes.
- Cite source URLs for external evidence; label AI-generated artwork clearly; use only self-made or permitted material for demos and tests; keep recorded demo videos out of git.
- Label estimates as estimates; record measurement methods and sanitized environment classes without personal hardware details, timestamps, raw traces, security-software observations, or private repository history.
- `mkdocs build --strict` must pass without broken links or anchors.
