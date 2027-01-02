> [!CAUTION]
> **Under active development — testing only, not for real work.**
> - This project is unfinished and has no release yet.
> - Features, settings, and project file formats may break or change without notice.
> - Projects made with it may stop opening in later builds — **always keep your own copies of your source files.**
> - No support, maintenance, or response to issues is promised.
> - **Licensing:** Everything in this repository except `examples/` and third-party components/notices is **All Rights Reserved (no license)** — you may view and fork it on GitHub under the GitHub Terms of Service, but you may not copy, modify, distribute, or use it without prior written permission. Only the standalone example plugins under [`examples/`](examples/) are licensed under the **MIT License** (`examples/LICENSE`). Third-party components remain under their own licenses (`THIRD_PARTY_NOTICES.md`). See [`LICENSE`](LICENSE) and [`CONTRIBUTING.md`](CONTRIBUTING.md).

# <img src="docs/assets/komadirector-32.png" alt="" width="32" height="32"> KomaDirector

**You direct. AI draws the in-betweens.**

KomaDirector is a desktop app where a person directs, AI draws, and still manga panels are joined into one video. Import and split manga pages into cuts, direct the action between two cuts with timed steps, generate and compare in-between candidates through swappable AI plugins, pick the key frames, and assemble them on a timeline to export an H.264 MP4 video.

The demo image in `docs/demo/` was AI-generated for this project.

## Available on `main`

- **Arrange.** Import cut images from files, folders, or ZIPs, reorder them in a virtualized grid, and save them in a project folder. Import and segment pages, adjust panel splits, and run per-cut preprocessing such as speech-bubble removal. Arrange can also import a storyboard JSON file and its in-between plan.
- **Fill.** Describe the action in a gap with timed steps, generate candidates in batches, and compare them side by side, by flipping, or with an onion-skin overlay. Use a mask to regenerate part of an image with a compatible plugin. Accept candidates as timed keys, subdivide gaps, and review accepted keys in a flipbook with pair notes. Fill shows evaluation scores and comments when a plugin supplies them. Generation supports a low-cost preview followed by a final run with the same seed. Gap classification suggests suitable plugins or a transition. A motion plugin can make a short clip for a gap, which plays in Fill and can fill the gap.
- **Timeline.** Build a main track from the ordered cuts and the chosen images and clips of each gap. Set durations, camera motion, focus and transitions, play a fast preview, and export an H.264 MP4 video with the built-in `render.webcodecs` plugin. An opt-in plugin (`upscale.waifu2x-cunet`) can enlarge clips.
- **Plugins, jobs, and assistant.** The default desktop bundle includes OpenCV/template (`builtin`), Gemini image generation (`gemini`), ComfyUI workflow packs (`comfyui`), and desktop rendering (`webcodecs`); deterministic fakes (`fake`) are for development and tests, and ACP agent plugins (`acp`, supporting agy, Claude Code, Codex, or a custom command) and `waifu2x` are opt-in. The UI generates settings forms from plugin schemas and shows plugin health, job progress, and run history. The assistant panel connects to an ACP agent and exposes app tools through MCP. The assistant uses the selected permission mode. Some actions can run without another prompt. Use only trusted agents and plugins. Agent tools can operate outside the app. A [plugin authoring guide](docs/plugin-authoring.md) and two [example plugins](examples/README.md) show how to write your own.
- **Windows installer.** It can be built from the repository, unsigned, with a bundled Python core. No installer has been released.

![Four original cuts with a selected Gemini in-between in each gap](docs/demo/gemini-in-betweens.jpg)

### In progress and planned

- Signed installers, a macOS build, and a first release. Desktop auto-update is written but has only been tested against a local feed.
- An accurate low-resolution render preview in the Timeline.
- Self-hosted browser mode.

See the [project status](docs/status.md) and the [requirements](docs/requirements.md) for details.

## Architecture

```text
React / TypeScript UI
├── shell-contract ── Electron ── starts and monitors the Python sidecar
│                  └─ browser mock shell (development and tests)
└── core-client ── local HTTP + WebSocket ── FastAPI sidecar
                                             ├── project folder and image serving
                                             └── job queue ── plugin contract ── plugins
```

- **UI and shell.** `@komadirector/shell-contract` defines the JSON commands and events for native operations such as file dialogs. Electron implements it today. A future Tauri shell could implement the same contract. The UI uses the typed `@komadirector/core-client` for project and job operations, and loads size-aware thumbnails over HTTP.
- **Core.** The Python sidecar binds to `127.0.0.1` and requires a per-launch token. It owns project data, the background job queue, plugin discovery, and cached results. Run records capture the plugin and version, inputs, settings, seed, and elapsed time.
- **Plugins.** Contract v2 defines eight roles: `segment`, `preprocess`, `prompt`, `generate`, `motion`, `evaluate`, `render`, and `upscale`. Plugins can run in the core process, in a separate process with its own Python environment over JSON lines, or on a remote host over HTTP. The core passes file inputs and manages project writes. Gemini and ComfyUI connections live in plugins.
- **Project format.** A movable project folder contains a versioned `project.json` (currently v11, specified in [`docs/project-format.md`](docs/project-format.md)), with relative paths to assets and run outputs. Source pages and cuts, derived images, gap assets, and run records live in `pages/`, `cuts/`, `derived/`, `gaps/`, and `runs/`. Thumbnails in `cache/thumbs/` can be rebuilt. The core migrates older projects in memory at open and writes the current format on the next write of `project.json`.

## Repository layout

| Path | Contents |
| --- | --- |
| [`app/`](app/) | npm workspaces for `ui`, `core-client`, `shell-contract`, `shell-electron`, `shell-mock`, `timeline-frame`, and `render-webcodecs` |
| [`core/`](core/) | Python sidecar, project format and migrations, jobs and runs, plugin contract and runners, generated OpenAPI spec |
| [`plugins/`](plugins/) | `builtin`, `fake`, `gemini`, `comfyui`, `webcodecs`, `acp`, and `waifu2x` plugin packages |
| [`examples/`](examples/) | Standalone example plugins (MIT License) |
| [`docs/`](docs/) | Requirements, phased plan, design documents, and wireframes |

## Development (for authorized contributors)

These instructions apply only to contributors who already have written permission to work with the main repository under [`LICENSE`](LICENSE) and who submit changes under [`CONTRIBUTING.md`](CONTRIBUTING.md) (no general license to copy, modify, or use the main code is granted).

Use Node.js 24 (`>=24.15.0` on 24.x) with npm and Python 3.12 with `uv`. From the repository root, set up the core's `.venv` with its development tools and local plugins, then run the Python tests:

```sh
cd core
uv sync --locked
uv run pytest
```

From the repository root again, install and build the app, then launch Electron. It starts the core from `core/.venv` by default. Set `KOMADIRECTOR_CORE_PYTHON` to override the interpreter.

```sh
cd app
npm ci
node node_modules/electron/install.js
npm run build
npm start -w @komadirector/shell-electron
```

Run app checks from `app/` after setting up the core:

```sh
npm run lint
npm run typecheck
npm test
npm run test:e2e
npm run test:electron -w @komadirector/shell-electron
npm exec -w @komadirector/ui -- playwright-core install chromium webkit
npm run test:ui -w @komadirector/ui
```

On Linux, run the Electron suite under `xvfb-run -a` and add `--with-deps` when installing the Playwright browsers, as in CI. The default Python suite skips live AI tests.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the contribution terms.

## Further reading

- [Requirements](docs/requirements.md) and [development plan](docs/plan.md)
- [Repository guide and architecture rules](AGENTS.md)
- [App and shell](app/AGENTS.md), [core and API](core/AGENTS.md), and [plugin contract and runners](plugins/AGENTS.md)
- [Plugin authoring guide](docs/plugin-authoring.md) and [example plugins](examples/README.md)
- [Security](SECURITY.md): how to report a weakness in private
- [Logging guide](docs/logging.md) and [contributing & API docs guide](docs/contributing.md)

## License and artwork

All rights are reserved for the [main project](LICENSE). Only the standalone [example plugins](examples/LICENSE) use the MIT License. Third-party components remain under their own licenses (see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)). Use artwork you have permission to load and publish. The app stores project files locally. Remote plugins and services such as Gemini receive the inputs you send them. Model weights are distributed separately under their own licences.
