> License: All rights reserved except the MIT-licensed examples ([`LICENSE`](../LICENSE)).
> Detailed acceptance criteria and implementation traceability live in [`docs/requirements.md`](requirements.md).

# KomaDirector: Architecture and Development Plan

A desktop application that lays out multiple cut images, fills the gaps between cuts with AI, and produces a video.
All AI and image processing is connected through plugins; the core does not depend on any specific AI model or vendor.

**Positioning:** KomaDirector is a local-first work tool for people who hold the rights to their cuts — creators animating their own work, studios, publishers, and licensed adaptations.

**Product core:** KomaDirector makes it easy for a person to decide the key images between cuts.
- Diffusion and image-generation models draw: text-to-image and image-to-image for keys, image-to-video for motion between keys.
- An assistant LLM translates the author's request into plugin parameters and the results back into plain language, and can propose and apply validated, user-approved edits to ComfyUI workflow packs (storing edits as versioned project-local packs while keeping bundled packs read-only).
- A ComfyUI pipeline sits behind a plugin whose parameters are meaningful and described.

## 1. Terms

| Term | Meaning |
|---|---|
| Cut | One original image loaded by the user |
| Gap | The space between two adjacent cuts; the unit of generation |
| Candidate | A result generated for a gap (an image or a short video clip) |
| Timeline | Cuts and chosen candidates arranged in playback order |
| Plugin | A swappable module that provides an AI or processing feature |

## 2. Functional Requirements

See [`docs/requirements.md`](requirements.md) for detailed implementation mappings and remaining gaps per requirement.

### 2.1 Projects and cuts
- **FR-1** Load multiple images (folder, files, drag and drop, zip) as cuts. `[Done]` `POST /cuts/import` imports readable images and reports `skipped` entries and `replacedBlank`; `POST /cuts/import/undo` provides a one-shot undo from the import notice guarded by `X-Project-Revision`.
- **FR-2** Reorder cuts by dragging or keyboard; add, delete, and duplicate cuts. `[Done]` Removing cuts and changing their order can be undone and redone in the Grid until the project is closed or the app restarts; see [Undo and Redo of the cuts](design/cut-undo.md). Undo of duplicate, splits and preprocessing steps comes later.
- **FR-3** Split an imported manga page automatically with a segmentation plugin and let the user adjust the polygons. `[Done — segment plugins, core pages/splits API, Arrange page-view split editor]`
- **FR-4** Save and reopen projects with relative paths so projects still open after their folder is moved. `[Done]`
- **FR-5** Import a storyboard JSON file (`storyboard.json`) and its `inbetween_plan.json`. `[Done — POST /cuts/import-storyboard]`

### 2.2 Filling gaps between cuts
- **FR-6** Selecting a gap opens an editing panel with the cuts on both sides. `[Done]`
- **FR-7** Write a prompt and negative prompt by hand or draft them with a prompt plugin (template, LLM/VLM, or ACP agent). `[Partial — manual, template, Gemini steps, and ACP prompt plugins done; local VLM pending]` A drafted prompt or external edit aims to preserve typed text, with outstanding draft-save races (`#23`): unchanged fields update directly while offering **Put back** for replaced user text (with **Undo** on dismiss), and fields being edited show the incoming text beside the field with **Use this text** and **Dismiss**.
- **FR-8** Choose a generation plugin and settings, generate N candidates, show progress, and support cancellation. `[Done for still images]`
- **FR-9** Choose candidates and place them in order on the timeline (`[Done]`; choosing a still for a gap is distinct from explicitly accepting a candidate as a key that splits the gap).
- **FR-10** Mask part of a candidate and regenerate only that region. `[Done]`
- **FR-11** Apply per-cut preprocessing while preserving originals. `[Done — Cut.preprocess pipeline, derived/ outputs, Source ⇄ result toggle; built-in package currently ships bubble removal]`
- **FR-12** Generate several gaps in one batch. `[Done]`
- **FR-13** Display scores, comments, and intent checklists from evaluation plugins. `[Done — stored in run records and read via GET /gaps/{after}/{before}/evaluations]`

### 2.3 Video
- **FR-14** Set duration, camera motion (zoom, pan, static), focus point, and transition (cut, fade, zoom) per timeline item. `[Done — Timeline inspector, PUT /timeline/items/{index}, edits preserved across rebuilds]`
- **FR-15** Fill a gap with a video clip instead of still images (`motion` and `upscale` plugins). `[In progress — gap classes, engine suggestions, transition fallback, clip panel, timeline clip items (fit/retime/upscaled), render timeline v2, render.webcodecs clip export, and Timeline preview playback done; per-class model evaluation and additional motion plugins pending]`
- **FR-16** Play a preview (fast on-screen preview and accurate low-resolution render preview). `[Partial — fast on-screen Canvas preview sharing @komadirector/timeline-frame done; accurate low-resolution <video> render preview pending]`
- **FR-17** Export the final video with a render plugin, choosing resolution, fps, and aspect ratio. `[Done — render.webcodecs and Timeline Export panel]`
- **FR-18** Background music, sound effects, and subtitle tracks. `[Deferred]`

### 2.4 Records and reproducibility
- **FR-19** Record plugin ID and version, settings, seed, input hashes, and elapsed time for every generation and render. `[Done]` ComfyUI runs also record workflow/mapping hashes, project-local snapshot paths (`revisions/rNNNN/`), and server-reported node/model versions where available; remote services' reported model versions are recorded where provided.
- **FR-20** Reuse cached results for identical inputs and settings. `[Done]` `ComfyUIPlugin.cache_tag()` includes `workflow_hash:mapping_hash` so edited packs invalidate stale cache entries.
- **FR-21** Clean up unchosen candidates. `[Partial — Fill provides preview, confirmation, and cleanup of unchosen candidate outputs; orphaned cuts/derived files remain]`

### 2.5 Assistant
- **FR-22** A right-side chat dock where any ACP agent operates the app through the app's MCP tools, with user approval for changes. `[Partial — dock, agent settings, permission modes, argument-bound grants, thread history in app data, and validated hash-bound workflow-pack editing done]`

## 3. Non-Functional Requirements

| Area | Requirement |
|---|---|
| Memory | The UI loads only visible images at screen-appropriate thumbnail tiers (O(viewport) DOM, `src` cleared on unmount, explicit `ImageBitmap` release). Zoom views never keep decoded full-resolution `<img>` elements pinned in the GPU process. |
| Project size | Soft warning above **500 cuts per project** (`CUT_SOFT_LIMIT = 500`), never a hard refusal. Imports above the threshold show a dismissible warning suggesting splitting into multiple projects. |
| Responsiveness | Goal: generation, rendering, and thumbnail work run in the background so the UI stays responsive. |
| Extensibility | Adding plugins requires no changes to core or UI code. |
| Stability | Plugin failures or renderer process exits never corrupt project data. |
| Portability | See [`docs/supported-platforms.md`](supported-platforms.md) for OS, architecture, browser, and plugin hardware support. |
| Security | App-managed secrets (API keys, tokens) are stored locally in `secrets.json` encrypted with Electron `safeStorage` (`app/shell-electron/src/secrets.ts`), handed to the core in memory via `PUT /runtime/env`, and applied to the core process `os.environ` (`connections.py`); real environment variables set at launch win. Secrets are never written to `project.json`, `settings.json`, `connections.json`, run records, or logs. |
| Assistant trust boundary | Approvals cover only the app's own MCP tools and API routes. The agent's built-in tools (shell, filesystem, web) are outside the trust boundary: the core starts the agent in an isolated app-data working folder (`<config>/agent-folders/<key>/`), refuses any `cwd` inside the project folder, and checks `project.json` SHA-256 after each turn to warn if the file changed externally. Workflow-pack edits are staged in memory, hash-bound under `MAX_ARGS_CHARS = 32_000`, shown as a core-computed plain-language diff with node safety tiers (built-in allowed, installed custom nodes warned, code/network/arbitrary-path nodes blocked, missing nodes rejected), and received project-local packs require explicit per-machine hash confirmation (`<config>/trusted-workflows.json`; reverting never auto-trusts restored hashes, and an approved edit of an unconfirmed pack does not confirm it, and a pack edited or created without an approval card (Auto, Always allow) is confirmed by the user before it runs). |
| License | All rights reserved except the MIT-licensed standalone examples ([`LICENSE`](../LICENSE)). Non-AI test data rules are in [`docs/requirements.md`](requirements.md). |

## 4. Architecture

```
Desktop shell (Electron; kept replaceable by Tauri)
 ├ UI: React + TypeScript — no shell imports; talks to the shell only through the shell contract
 │   cut list (virtual scrolling) · gap editing · timeline · preview · assistant dock
 ├ Shell backend (Node now, Rust if Tauri) — thin, no business logic
 │   windows, menus, native dialogs, file drop, sidecar launch/monitoring, updates,
 │   OS secret store (secrets.* contract)
 └ Core sidecar (Python 3.12)
     project model · job queue · run records · plugin manager · image serving + thumbnail cache
       └ plugins (in-process, separate process, remote API)
```

- **UI ↔ Core:** Local HTTP + WebSocket API (`v3`, bound to `127.0.0.1` with a per-launch bearer token and `X-KomaDirector-Grant` for assistant changes). Desktop shell and core update together.
- **UI ↔ Shell:** Small typed **shell contract** (`v3`, JSON-only commands and events). Switching shells means re-implementing this contract (`app/AGENTS.md`).
- **Image serving:** Images are never sent as byte arrays over IPC; the UI fetches tier-sized URLs from `GET /img/<id>?w=256`. Image decoding and thumbnail caching live in the core so the shell has none to port.
- **Python core:** Chosen for the AI ecosystem and image-processing libraries. Performance-critical hot paths may move to Rust extension modules later only if a benchmark proves a bottleneck, keeping the API and plugin contract unchanged.

## 5. Plugins

### 5.1 Roles

| Role | Input → output | Built-in / examples |
|---|---|---|
| `segment` | page → list of cuts | `segment.opencv`, trained detectors |
| `preprocess` | image → image | `preprocess.bubbles-heuristic`, alignment |
| `prompt` | cuts A, B, intent → prompt, negative prompt, steps | `prompt.template`, `prompt.gemini-steps`, `prompt.acp-*` |
| `generate` | A, B, prompt, (mask, references) → image candidates | `generate.gemini`, `generate.comfyui-*`, `generate.acp-*`, diffusers |
| `motion` | A, (middle), B, prompt → video clip | `motion.comfyui-flf2v`, RIFE, image-to-video models |
| `evaluate` | A, B, candidate, intent → score, comment, checklist | VLM review, embedding similarity |
| `upscale` | clip, target size → enlarged clip | `upscale.waifu2x-cunet` (opt-in process plugin), `upscale.fake-lanczos` |
| `render` | timeline → video file | `render.webcodecs` (default desktop), `render.ffmpeg` (planned optional external CLI) |

### 5.2 Common contract

```python
class Plugin(Protocol):
    id: str                      # "comfyui.sdxl"
    version: str
    role: Role
    capabilities: set[str]       # "two_references", "mask", "img2img", "batch", "video_out"
    settings_schema: type[BaseModel]   # input fields generated automatically in the UI
    def health(self) -> Health: ...
    def run(self, job: Job, settings: BaseModel, progress: Progress) -> Result: ...
```

- **Contract v2** carries structured `Intent`, `KeyTiming`, `references`, `sketch`, neighbour keys, proposed settings, checklist results, gap classes (`same-shot` | `cut` | `large-motion`), route hints (`route_*`), `MotionLimits`, two-stage preview/finalize (`x-komadirector-preview`), and optional `WorkflowEditable` / `ConditionalWorkflowWriter` protocols (`plugins/AGENTS.md`).
- **Runners:** `in_process`, isolated `process` virtual environments (JSON lines), and `remote` HTTP (`wire v1`/`v2`).
- **Settings UI:** Auto-generated from Pydantic JSON Schema via `@rjsf/core` and `@cfworker/json-schema` (eval-free under strict CSP).
- **Authoring:** See [`docs/plugin-authoring.md`](plugin-authoring.md) and [`examples/plugins/`](../examples/plugins/).

## 6. Data

```
<project>/
  project.json
  cuts/          originals (never modified)
  derived/       preprocessing results
  gaps/<id>/     candidates and masks (gaps/<after>~<before>/masks/<sha256>.png)
  pages/         imported source pages for split editing (FR-3)
  runs/          one record per job (<job id>.json), outputs (<job id>/), and assistant records (assistant/)
  workflows/     project-local workflow packs (<slug>/workflow.json, mapping.json, meta.json, revisions/rNNNN/)
  cache/thumbs/  thumbnails (regenerated if deleted)
  renders/       render timelines and exported videos
```

The full specification of `project.json` (**format v11**) is in [`docs/project-format.md`](project-format.md), with the generated JSON Schema in `core/project.schema.json`. Opening an older project migrates it in memory and writes v11 on the next write of `project.json`; newer formats are refused.

A root gap belongs to a pair of original cuts (`after`, `before`). It is active while those cuts are adjacent; reordering keeps inactive root trees intact, while deleting an endpoint removes its root gap subtree and keys. Explicitly accepting a candidate as a key stores it in `keys` and recursively splits that gap into left and right child gaps (distinct from choosing a still for playback).

## 7. Video Production Flow

The end-to-end user flow (untitled project, import, arrange, fill, optional assistant, timeline, export, Save as) is illustrated in `docs/wireframes/scenario.html`.

1. **Build timeline:** Automatic timeline construction assigns default cut durations and camera motions.
2. **Edit and preview:** The Timeline inspector (`PUT /timeline/items/{index}`) edits duration, motion, focus, transition (or `fit`/`retime` for clip items), recording author overrides in `edited` so rebuilds preserve them. When a cut directly follows the preceding cut with no gap frames, the transition is stored on the gap so Fill and Timeline share one source of truth.
   - **Timing rules:** The **Timeline** owns every cut's duration and each gap's length; a **key** owns only its relative offset (`timeFrames`) inside its parent gap (`PUT /keys/{key_id}/time`).
     1. Editing a cut's duration or a gap's length ripples all later items; keys move with their gap.
     2. Editing an item inside a gap shifts only the next boundary in that gap (except lengthening the last item, which lengthens the gap and ripples).
     3. Keys stay strictly inside their gap and in order; moves or shortenings that violate this are refused with the offending key named.
     4. Non-key chosen stills share their leaf gap's span evenly by default.
     5. Every image on the timeline has at least one frame. When a build finds more images before a key than its offset has frames, it moves the key later to the smallest offset that fits them and saves that offset, so key and timeline agree; a key that has no offset yet gets the automatic length of what comes before it, when another key of the gap has one, limited to the room left by its placed outer key and the gap's known length (at least one frame per image) so neither moves when everything fits. In a gap where no key has an offset, the offsets stay unset (0) and the keys follow the images. Keys after it in the same gap keep their distance to it. The gap keeps its length when everything still fits and gets longer otherwise. The page shows the new offset, without a separate notice. Until that build the timeline counts as out of date.
     6. A build keeps every duration of a gap that plays the same images between the same cuts, with its keys in the same places and its length unchanged, so trims and a set gap length stay. An edit that it cannot keep is listed after the build.
3. **Export with a render plugin:**

| Render plugin | Role | Characteristics |
|---|---|---|
| `render.webcodecs` (default desktop) | Headless Electron Canvas + WebCodecs `VideoEncoder` + Mediabunny | Reuses Electron runtime, shares Canvas 2D drawing code (`@komadirector/timeline-frame`) with Timeline preview, exports H.264 MP4 (`prefer-software` default) or VP9 WebM; supports render timeline v1 and v2 (GIF, WebP, MP4, WebM clips). Software H.264 repeats deterministically on the same machine and runtime. |
| `render.ffmpeg` (planned optional CLI) | Invokes user-installed `ffmpeg` over a process boundary (never bundled) | Covers Linux server mode, power-user codecs, and `-bitexact` output without bundling GPL binaries. |

Remotion is not adopted as default because its Company License is non-OSI for teams larger than three and it would bundle a duplicate Chromium runtime.

Once video clips are present, the core writes **render timeline v2** (`RenderTimelineV2`) for renderers declaring `timeline_v2` and the required `clip_*` capabilities, and continues writing v1 for still-only timelines (`plugins/AGENTS.md`).

## 8. Architecture and Technology Choices

| Area | Choice | Rationale and active limits |
|---|---|---|
| Desktop shell | Electron (isolated behind `@komadirector/shell-contract`) | Identical Chromium rendering across Windows and macOS (avoiding WKWebView divergence on macOS) and fast image protocol serving. Strict UI/shell separation keeps a future Tauri backend viable (`app/AGENTS.md`). |
| Platforms | Windows x64; macOS Apple Silicon (target, no installer yet; Apple Silicon benchmark in `#1`) | Intel Macs are out of scope: macOS 26 is their last release and PyTorch no longer ships x86_64 macOS wheels. See [`docs/supported-platforms.md`](supported-platforms.md). |
| UI & Core | React 19 + TypeScript; Python 3.12 sidecar; local HTTP/WS | Strict TypeScript, eval-free CSP UI (`@rjsf/core` + `@cfworker/json-schema`). Python core hosts AI/CV plugins; Rust extension modules are considered only if a benchmark proves a bottleneck. |
| UI layout & settings | Arrange / Fill (default) / Timeline; app settings in core; secrets in shell `secrets.json` | Left virtualized cut strip, multi-chosen per gap, overlay mask editor, Arrange page-split view, OS-following Light/Dark theme. App-managed secrets are stored locally in `secrets.json` encrypted with Electron `safeStorage` (`secrets.*`), handed to the core in memory via `PUT /runtime/env`, and applied to the core process `os.environ` (`connections.py`); non-secret endpoints live in `connections.json`; real environment variables win. |
| Logging | Stdlib `logging` (core) + `FileLogger` (shell) | Per-run files capped at 5 MiB (10 runs kept), central redaction on both sides, default logs hold structured lifecycle/error categories only; raw outside text requires opt-in diagnostic mode (`docs/logging.md`). |
| Sidecar bundle | Embedded `python-build-standalone` CPython 3.12 (`core/packaging/build-bundle.ps1`) | Starts fast without frozen-mode workarounds and can create isolated plugin virtual environments (`python -m komadirector plugins install`) without a second Python. Default bundle includes `builtin`, `gemini`, `comfyui`, and `webcodecs`; `acp`, `waifu2x`, and `fake` stay out. |
| Clip upscaler (`upscale` role) | `upscale.waifu2x-cunet` (`plugins/waifu2x/`, opt-in) | Uses official `waifu2x-ncnn-vulkan` (MIT) without PyTorch/CUDA on supported platforms with a successfully probed hardware Vulkan GPU (no CPU path). Never bundled: users accept the MIT licence once and download the pinned release archive. Without an upscaler, the renderer scales clips directly. |
| Generation & workflow packs | `generate.gemini` + `plugins/comfyui/` (`WorkflowEditable`) | Gemini REST API (`GEMINI_API_KEY`; seed reproducibility is not guaranteed). ComfyUI runs externally (GPL-3.0, never bundled); assistant edits target project-local packs (`<project>/workflows/<slug>/`) with immutable `revisions/rNNNN/`, node safety tiers, plain-language diffs, conditional writes, and per-machine trust (`<config>/trusted-workflows.json`). |
| Assistant & ACP plugins | Generic ACP client + app MCP server; opt-in `plugins/acp/` | Core speaks only generic ACP/MCP; four permission modes (`manual`, `accept_edits`, `plan`, `auto`; no bypass; external/network plugins always ask). `plugins/acp/` provides opt-in `prompt.acp-*` and `generate.acp-*` plugins (one plugin per agent so commands never travel in project run records). |
| Project opening & serial queue | Core-minted `opening` + per-opening FIFO operation queue (`docs/design/project-opening.md`, `docs/design/project-opening-queue.md`) | Main-token W and L operations require `X-Project-Opening` (or legacy `X-Project-Session` alias; 428 if missing, 409 on mismatch), while agent-token (`A`) and global (`G`) operations and mode downgrades follow their own rules (`api/state.py`, `api/assistant_routes.py`). Lifecycle transitions swap snapshots atomically, retire the old queue, and cancel/discard stale jobs and grants. |
| Save as & untitled preservation | Copy-only Save as on local drives; preserve user work | `POST /project/save-as` stages into a private sibling folder, publishes via atomic rename, marks the original `.komadirector-saved.json`, and never deletes or moves the original (recovery, restore, and dismiss UI in `#13`, network drives `#14`, edge cases `#15`). Untitled projects with content or assistant threads are preserved on launch and listed via `GET /project/untitled/kept`. |
| Editing safety | Explicit Save (disk verification pending, `#22`), leave guards, and conflict checks | `Save` flushes registered field drafts and waits for in-flight writes (without re-reading `project.json` from disk); `Save` and `Save as` report remaining unapplied drafts (including key offsets and suggested steps) as "Not applied yet"; leaving a workspace/gap/project saves typed fields first and stops once for unapplied drafts (intent, page splits, mask, key offset, suggested steps) or unsaved job results. Conflict checks (`SplitsConflictError`, `IntentConflictError`, Put back / Keep mine offers) aim to prevent silent overwrites from concurrent edits (known edge cases in `#23`, `#61`, `#70`). |
| Distribution & updates | GitHub Releases (`KomaDirectorDev/komadirector-releases`) + `electron-updater` | Stable channel only; check on launch with user-controlled download and restart (#2). Windows NSIS signing runs only from `main` in the protected `release` environment (`docs/release.md`). Self-hosted server mode uses the same UI and core without a public SaaS service. |
| Positioning, responsible use & licences | Local-first rights-holders tool; all rights reserved (`examples/` MIT) | No comic-site scraping or watermark/signature removal; self-made or permitted demos/tests only; never bundle/mirror model weights or GPL programs; permissive default model licences only. Recorded third-party licence exceptions (Electron LGPL `ffmpeg.dll`, OpenCV LGPL FFmpeg, Mediabunny MPL-2.0, certifi MPL-2.0) and FFmpeg corresponding-source publishing rules are documented in [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) and [`docs/release.md`](release.md). |

## 9. Development Status and Roadmap

| Phase | Scope | Status |
|---|---|---|
| **0. Validation** | Shell selection (Electron vs Tauri) and image-serving architecture | **Done on Windows** (Electron chosen); Apple Silicon benchmark tracked in #1 |
| **1. Core** | Project model, migrations, atomic save, thumbnail cache, local API | **Done** |
| **2. Plugin system** | Contract v2, runners (`in_process`/`process`/`remote`), job queue, run records, cache | **Done** |
| **3. Shell and UI skeleton** | Electron shell, mock shell, sidecar lifecycle, Arrange grid, Jobs/Plugins drawers | **Done on Windows** (500-cut soft limit; Apple Silicon benchmark tracked in `#1`) |
| **4. Gap filling** | Fill workspace, RJSF settings UI, built-in CV/template plugins, `generate.gemini` | **Done** |
| **4b. Key loop** | Recursive key tree, Intent/KeyTiming, ComfyUI workflow packs + graph editing, flipbook, two-stage preview/finalize, ACP assistant | **In progress** — implementation done; structured multi-arm quality comparison (author keys + I2V vs direct I2V) pending |
| **5. Editing** | Mask editor, partial regeneration, evaluation display, storyboard import, page split editor, per-cut preprocessing | **In progress** — core editing features and Fill unchosen-candidate cleanup done; orphaned cuts/derived cleanup (FR-21) planned |
| **6. Timeline and render** | Timeline editing, fast preview, `render.webcodecs` export | **In progress** — `render.webcodecs`, fast preview, and Timeline editing done; accurate `<video>` preview and optional `render.ffmpeg` CLI plugin planned |
| **7. Video gaps** | Gap classes, engine routing, `motion` clips, `upscale.waifu2x-cunet`, render timeline v2 | **In progress** — pipeline, clip playback, `render.webcodecs` v2, and `upscale.waifu2x-cunet` done; additional motion plugins and per-class evaluation pending |
| **8. Distribution** | Sidecar bundle, installers, signing/notarisation, auto-update, plugin authoring docs | **In progress** — Windows bundle, unsigned/signed NSIS workflow, and plugin docs done; macOS bundle/installer (no installer yet), public auto-update verification (`#2`), and Electron GPU startup freeze mitigation (`#17`, `#34`) pending |

## 10. Risks and Mitigations

| Risk | Mitigation |
|---|---|
| Sidecar bundle size and distribution | Embedded CPython bundle with hash-pinned wheels (`builtin`, `gemini`, `comfyui`, `webcodecs`); heavy model plugins install into separate per-plugin virtual environments (`python -m komadirector plugins install`). |
| Dependency conflicts between AI plugins | Run heavy plugins in isolated `process` virtual environments or `remote` HTTP servers. |
| Interpolation morphing across hard cuts | Classify gaps (`same-shot` / `cut` / `large-motion`), suggest engines per class, and treat plain transitions as a first-class option for `cut` gaps. |
| Memory growth on large projects | Virtualized cut grid with O(viewport) DOM, tier-snapped thumbnails, unmount `src` release, explicit `ImageBitmap` cleanup, and screen-sized zoom views. |
| Electron GPU startup freezes | Tracked in #17 and #34; CI uses `--compositing=cpu` for stability while release verification tests product compositing. |
| Misuse or licence compliance | Local-first positioning for rights holders, no infringement-oriented features, permissive default model licences, GPL isolation over HTTP/process boundaries, and corresponding-source publishing for shipped LGPL FFmpeg libraries (`THIRD_PARTY_NOTICES.md`, `docs/release.md`). |
| `project.json` schema evolution | Versioned migrations (`CURRENT_VERSION = 11`), generated JSON Schema (`core/project.schema.json`), and schema/fixture staleness tests. |
