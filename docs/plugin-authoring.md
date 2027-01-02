# Plugin Authoring Guide

KomaDirector separates all image processing and AI work from the core. The core manages projects, the job queue, run records, caching, and plugin discovery; plugins implement the eight processing roles (`segment`, `preprocess`, `prompt`, `generate`, `motion`, `evaluate`, `upscale`, `render`).

This guide covers everything needed to write, register, serve, and test a third-party plugin against **plugin contract v2** (`core/src/komadirector/plugins/contract.py`).

---

## 1. Quick Start: A Minimal Plugin

A plugin is any Python object that satisfies the `komadirector.plugins.Plugin` protocol. Plugins import only from `komadirector.plugins` (never other `komadirector.*` modules) and do **not** declare `komadirector-core` as a runtime dependency — the core loads them.

```python
from __future__ import annotations

from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from komadirector.plugins import Health, Job, PreprocessInput, Progress, Result, Role


class InvertSettings(BaseModel):
    enabled: bool = Field(True, description="Invert image colours")


class ExampleInvert:
    id = "preprocess.example-invert"
    version = "0.1.0"
    role = Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = InvertSettings
    uses_seed = False  # output does not depend on job.seed
    network = False  # nothing leaves this computer

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: InvertSettings, progress: Progress) -> Result:
        assert isinstance(job.input, PreprocessInput)
        progress.check_cancelled()
        with Image.open(job.input.image) as img:
            out_img = ImageOps.invert(img.convert("RGB")) if settings.enabled else img.convert("RGB")
        out_path = job.output_dir / "output.png"
        out_img.save(out_path)
        progress.report(1.0, "done")
        return Result.success([out_path], model=f"{self.id}@{self.version}")


# Used when dropped into <config_dir>/plugins/ or referenced by an entry point
PLUGINS = [ExampleInvert]
```

To try it immediately without packaging, save the file as `<config_dir>/plugins/example_invert.py` and restart the core. For distributable plugins, register via Python entry points (Section 6).

---

## 2. The Plugin Contract (v2)

The source of truth is `core/src/komadirector/plugins/contract.py` (`CONTRACT_VERSION = "2"`).

```python
class Plugin(Protocol):
    id: str                             # "<role>.<name>", lower case
    version: str                        # non-empty string
    role: Role                          # one of the 8 Role values
    capabilities: frozenset[str]        # lower_snake_case names
    settings_schema: type[BaseModel]    # Pydantic v2 model

    def health(self) -> Health: ...
    def run(self, job: Job, settings: Any, progress: Progress) -> Result: ...
```

### Required attributes

| Attribute | Rules enforced by `check_plugin(obj)` |
|---|---|
| `id` | String matching `^[a-z]+\.[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*$`. The prefix before the first `.` **must** equal `role.value` (e.g. `generate.my-model`). |
| `version` | Non-empty string (e.g. `"1.0.0"`). Included in run records and the result cache key. |
| `role` | A `Role` enum value: `Role.SEGMENT`, `Role.PREPROCESS`, `Role.PROMPT`, `Role.GENERATE`, `Role.MOTION`, `Role.EVALUATE`, `Role.UPSCALE`, or `Role.RENDER`. |
| `capabilities` | `set[str]` or `frozenset[str]` of `lower_snake_case` names matching `^[a-z][a-z0-9_]*$`. |
| `settings_schema` | A Pydantic v2 `BaseModel` subclass whose `model_json_schema()` succeeds, with at most 64 levels of nested objects and lists and at most 10,000 of them. |

### Optional attributes and methods

| Member | Default | Purpose |
|---|---|---|
| `resource: str` | `"cpu"` | Concurrency pool name (`^[a-z][a-z0-9_]*$`). The core `JobQueue` limits concurrent runs per pool (`cpu`: 2, `gpu`: 1, `remote`: 4, unknown pools: 1). Use `"gpu"` for local models and `"remote"` for HTTP APIs. |
| `network: bool` | `False` in process, unknown for a process plugin | Set `network = True` when jobs may send data off the device, and `network = False` when they never do. **Always declare it in a plugin that may run as a process plugin:** without it, or with a value that is not a boolean, the core cannot tell and treats the plugin as external, so Auto and Always allow ask before running jobs on it. **Exception:** a plugin object loaded in the core's own process that leaves the flag out counts as local, and nobody is asked. A remote plugin is always external. `plan` refuses changes; other permission modes require confirmation for jobs classified external. |
| `uses_seed: bool` | `True` | Set to `False` when output does not depend on `job.seed` (templates, deterministic preprocessing, deterministic renders). The result cache then ignores the seed. |
| `motion_limits: MotionLimits` | `None` | Optional on `Role.MOTION` plugins. Declares native output sizes, frame range, and frame rate (see Section 3.5). |
| `cache_tag(self) -> str` | `""` | Optional method. Return a non-empty string when output depends on an external runtime or model file not captured by `version`; it is hashed into the result cache key. |

Call `komadirector.plugins.check_plugin(plugin)` in your tests — it runs the exact validation the core runs at registration and raises `PluginContractError` with a descriptive message on any violation.

---

## 3. Roles, Inputs, Capabilities, and `Result.data`

Every job passes a `Job(id, input, output_dir, seed)` where `job.input` is the frozen Pydantic model for the plugin's role. All input files are `pathlib.Path` objects.

### Known capabilities

The UI and core recognize these capability strings (`KNOWN_CAPABILITIES`). Plugins may declare additional `lower_snake_case` capabilities; the UI ignores unknown ones.

| Capability | Roles | Meaning |
|---|---|---|
| `two_references` | `generate`, `motion` | Uses both `cut_a` and `cut_b` as visual references. |
| `mask` | `generate` | Supports partial regeneration of the white area in `mask` on top of `base`. The core refuses masked jobs for plugins without `mask`. |
| `img2img` | `generate` | Supports editing/conditioning on `base`. |
| `batch` | `generate` | Supports generating `count > 1` candidates in one job. |
| `video_out` | `motion` | Outputs a video or animated clip. |
| `intent` | `prompt`, `generate`, `motion`, `evaluate` | Uses the structured `Intent` object (`description`, `steps`, `camera`, `keep`, `avoid`). |
| `key_timing` | `prompt`, `generate`, `motion`, `evaluate` | Uses `KeyTiming` (`time_sec`, `prev_time_sec`, `next_time_sec`, `.fraction`). |
| `references` | `generate`, `motion` | Uses `references`, `sketch`, `neighbor_before`, `neighbor_after`. |
| `intent_steps` | `prompt` | Returns suggested timed beats in `data["steps"]` (list of `IntentStep` dicts). |
| `gap_class` | `prompt` | Classifies the gap and returns `data["gap_class"]` (`"same-shot"`, `"cut"`, or `"large-motion"`). |
| `route_same_shot` | `generate`, `motion` | Suggested by Fill for `same-shot` gaps. |
| `route_cut` | `generate`, `motion` | Suggested by Fill for `cut` gaps. |
| `route_large_motion` | `generate`, `motion` | Suggested by Fill for `large-motion` gaps. |

The core populates `intent`, `timing`, `references`, `sketch`, `neighbor_before`, and `neighbor_after` whenever available; a plugin that does not declare those capabilities simply ignores them.

### 3.1 `segment`

- **Input (`SegmentInput`):** `page: Path`
- **Outputs:** Cropped cut image files in `job.output_dir`, in reading order (e.g. `cut_01.png`, `cut_02.png`, ...). Return `outputs=[]` for a blank page.
- **`Result.data`:** `{"cuts": [{"box": [x, y, w, h], ...}, ...]}` (optionally polygons for the Arrange split editor).

### 3.2 `preprocess`

- **Input (`PreprocessInput`):** `image: Path`
- **Outputs:** One processed image file in `job.output_dir` (`outputs=[out_path]`). Never modify `job.input.image` in place.
- **Tip:** Set `uses_seed = False` if preprocessing is deterministic.

### 3.3 `prompt` (and `gap_class`)

- **Input (`PromptInput`):**
  - `cut_a: Path`, `cut_b: Path`
  - `intent: Intent | None = None` (`intent.as_text()` renders plain lines)
  - `timing: KeyTiming | None = None` (`timing.fraction` gives `0..1` position between A and B)
- **Outputs:** Usually `[]`.
- **`Result.data` keys (constants in `komadirector.plugins`):**
  - `DATA_PROMPT` (`"prompt"`): `str` — the drafted prompt.
  - `DATA_NEGATIVE_PROMPT` (`"negative_prompt"`): `str` — negative prompt.
  - `DATA_SETTINGS` (`"settings"`): optional `dict[str, JsonValue]` — proposed settings keyed by the *target generate plugin's* settings field names. These are proposals; the caller validates them with `validate_settings` before use.
  - `DATA_GAP_CLASS` (`"gap_class"`): when the plugin declares `"gap_class"`, one of `GAP_CLASSES` (`"same-shot"`, `"cut"`, `"large-motion"`). The core stores it on the gap unless the author already chose a class; unknown values or plugins without `"gap_class"` are ignored.
  - `"steps"`: when the plugin declares `"intent_steps"`, a list of `{"at": <0..1>, "text": "<beat>"}` dicts matching `IntentStep`.

### 3.4 `generate`

- **Input (`GenerateInput`):**
  - `cut_a: Path`, `cut_b: Path`
  - `prompt: str = ""`, `negative_prompt: str = ""`
  - `mask: Path | None = None` — single-channel mask where white (`255`) is the region to regenerate (requires capability `"mask"`).
  - `base: Path | None = None` — image that `mask` applies to (usually a previous candidate).
  - `count: int = 1` (`1..64`) — number of candidates to write.
  - `intent: Intent | None = None`, `timing: KeyTiming | None = None`
  - `references: tuple[Path, ...] = ()`, `sketch: Path | None = None`
  - `neighbor_before: Path | None = None`, `neighbor_after: Path | None = None`
- **Outputs:** `count` candidate image files in `job.output_dir`, in candidate order.
- **Mask rule:** When `mask` is set and the plugin declares `"mask"`, pixels outside the white area must remain identical to `base` (or the untouched image).
- **Routing:** Declare `route_cut`, `route_large_motion`, and/or `route_same_shot` for gap classes your generator handles well. Do not declare a default route for non-commercial weights.

### 3.5 `motion` (and `motion_limits`)

- **Input (`MotionInput`):**
  - `cut_a: Path`, `cut_b: Path`, `middle: tuple[Path, ...] = ()`
  - `duration_frames: int = 24` (`>= 1`), `fps: int = 30` (`>= 1`)
  - `prompt: str = ""`, `negative_prompt: str = ""`
  - `intent: Intent | None = None`, `timing: KeyTiming | None = None`
  - `references: tuple[Path, ...] = ()`
  - `neighbor_before: Path | None = None`, `neighbor_after: Path | None = None`
- **Outputs:** First output is the video/animated clip file in `job.output_dir`. Supported clip media types served and accepted by the core are `.gif`, `.webp`, `.mp4`, and `.webm`.
- **Capabilities:** Declare `"video_out"`, plus `"two_references"`, `"intent"`, `"key_timing"`, `"references"`, and any applicable `route_*` capabilities.
- **Declaring `motion_limits`:** Open interpolation and image-to-video models often produce fixed sizes or short frame counts. A `motion` plugin can declare an optional `motion_limits` attribute:
  ```python
  from komadirector.plugins import MotionLimits, MotionSize

  class MyMotionPlugin:
      role = Role.MOTION
      motion_limits = MotionLimits(
          sizes=(MotionSize(width=512, height=320),),  # empty tuple = follows input size
          min_frames=2,
          max_frames=16,   # None = no upper limit
          fps=8,           # None = any requested MotionInput.fps
      )
  ```
  - The core refuses jobs outside `[min_frames, max_frames]` before queueing (HTTP 400), exposes the limits in `GET /plugins` as `motionLimits`, and the Fill UI clamps the frame count and shows the native sizes.
  - `max_frames < min_frames` is rejected when constructing `MotionLimits`.
  - Over the process/remote wire, `GET /describe` carries `motionLimits` in camelCase: `{"sizes": [{"width": 512, "height": 320}], "minFrames": 2, "maxFrames": 16, "fps": 8}` (omitted when unset, so wire v1/v2 stay compatible).
- **`Result.data` keys for `motion`:** Report the clip's actual properties so the core can store them on `Gap.clip` and validate them against `motion_limits`:
  - `"frames"` (`DATA_FRAMES`): `int`
  - `"fps"` (`DATA_FPS`): `int | float`
  - `"width"` (`DATA_WIDTH`): `int`
  - `"height"` (`DATA_HEIGHT`): `int`

### 3.6 `evaluate`

- **Input (`EvaluateInput`):**
  - `cut_a: Path`, `cut_b: Path`, `candidate: Path`
  - `prompt: str = ""`, `intent: Intent | None = None`, `timing: KeyTiming | None = None`
- **Outputs:** Usually `[]`.
- **`Result.data` keys:**
  - `DATA_SCORE` (`"score"`): `float` in `0..1` (higher is better). The Fill workspace displays it on the candidate and sorts by score; missing or non-numeric values render as `–`.
  - `DATA_COMMENT` (`"comment"`): short human-readable `str`.
  - `DATA_CHECKLIST` (`"checklist"`): when `job.input.intent` is set (and not empty), return one `ChecklistResult` dict per item in `job.input.intent.checklist()` (stable ids `step:N`, `camera`, `keep:N`, `avoid:N`):
    ```python
    from komadirector.plugins import ChecklistResult, ChecklistStatus, DATA_CHECKLIST

    verdicts = [
        ChecklistResult(
            id=item.id,
            status=ChecklistStatus.UNSURE,  # "satisfied" | "missed" | "unsure"
            reason="heuristic evaluator cannot verify semantic content",
        ).model_dump(mode="json")
        for item in job.input.intent.checklist()
    ]
    ```

### 3.7 `render` (and `upscale`)

- **Input (`RenderInput`):**
  - `timeline: Path` — JSON file written by the core; load v1 timelines with `RenderTimeline.load(job.input.timeline)`, or both v1 and v2 clip timelines with `load_render_timeline(job.input.timeline)`.
  - `width: int` (`> 0`), `height: int` (`> 0`), `fps: int` (`> 0`).
- **Clip timelines (v2) and `upscale`:** Renderers that support video clips opt in by declaring `timeline_v2` plus the supported `clip_gif` / `clip_webp` / `clip_mp4` / `clip_webm` capabilities. For `UpscaleInput` (`Role.UPSCALE`) and full render timeline v2 details, see [`plugins/AGENTS.md`](../plugins/AGENTS.md) ("Motion plugins" and "Render").
- **Timeline entries (`TimelineEntry`):**
  - `image: Path` — absolute path to the frame image.
  - `duration_frames: int` (`>= 1`).
  - `motion: str` — preset name such as `"static"`, `"zoom_in"`, `"pan_left"`. Renderers must ignore motion preset names they do not recognize instead of failing.
  - `transition: str` — how the entry starts (`"cut"`, `"fade"`, ...).
- **Outputs:** `[video_path]` in `job.output_dir`. Write to `<output>.part` and atomically rename on completion so partial files are never exposed.
- **Caching:** Set `uses_seed = False` and implement `cache_tag() -> str` if output depends on an external encoder or runtime version (e.g. Electron + Mediabunny or `ffmpeg` version). The core hashes every timeline image into the cache key so changing any image invalidates cached renders.

---

## 4. Settings Schema, UI Forms, Preview Settings, and Secrets

### Auto-generated UI forms

The desktop UI renders plugin settings from `settings_schema.model_json_schema(mode="validation")` using `@rjsf/core` and `@cfworker/json-schema` (eval-free under strict CSP).

- Use Pydantic v2 `Field(...)` with explicit bounds (`ge`, `le`, `min_length`, `max_length`, `pattern`), `Literal[...]` for dropdowns, and a clear `description` on every field.
- Give every field a default where possible. `default_settings(plugin)` returns `None` if any field is required.
- **Keep exact field names:** settings keys are never converted to camelCase.
- **No silent unknown keys:** `validate_settings(plugin, values)` rejects any unknown key with a Pydantic `ValidationError` (`extra_forbidden`), even if your model does not set `extra="forbid"`.

### Preview settings (two-stage generation)

Generators can mark fields that make a fast preview run cheaper using `json_schema_extra={"x-komadirector-preview": <value>}`:

```python
class MyGenSettings(BaseModel):
    max_side: int = Field(
        1024,
        ge=64,
        le=4096,
        description="Longest side of generated images in pixels",
        json_schema_extra={"x-komadirector-preview": 256},
    )
    steps: int = Field(
        28,
        ge=1,
        le=100,
        description="Diffusion sampling steps",
        json_schema_extra={"x-komadirector-preview": 10},
    )
```

When the core runs a preview job (`POST /jobs` with `stage: "preview"`), it overlays those values onto the requested settings while keeping the same seed; `POST /jobs/{id}/finalize` then runs with the full settings. Keep the model itself unchanged in preview mode so preview and final outputs stay comparable.

### Secrets (`EnvVarName`) and endpoint URLs

- **Never store API keys or tokens in settings.** Declare secret fields with `EnvVarName`:
  ```python
  import os
  from komadirector.plugins import EnvVarName

  class ApiSettings(BaseModel):
      api_key_env: EnvVarName = Field(
          "MY_SERVICE_API_KEY",
          description="Environment variable holding the API key",
      )
  ```
  `EnvVarName` validates identifier syntax (`^[A-Za-z_][A-Za-z0-9_]*$`) and adds `"x-komadirector": "env-var"` to the JSON Schema so the UI renders an env-var hint.
- Only KomaDirector's known schema extension keys (`x-komadirector`, `x-komadirector-preview`, and `x-komadirector-capability`, defined in `KNOWN_SCHEMA_EXTENSIONS`) are recognized. Any other `x-...` extension key in schema position is ignored and treated as external at the assistant permission boundary so Auto and Always allow ask before running jobs on that plugin. The same goes for references the core does not follow: a `$ref` that is not a plain `#/...` pointer or contains `%`, an `$id` below the root, `$dynamicRef` and `$recursiveRef`. Pydantic does not write these by itself. The core logs one summary warning (the plugin id and the number of keys) per plugin and set of such keys; a process or remote plugin gets one each time it is described.
- Read the secret only inside `health()` / `run()` via `os.environ.get(settings.api_key_env)` and **sanitize it out of any error messages** returned in `Result.failure(...)` or `Health`.
- The user sets the value without touching the environment: the app settings dialog (Settings → Connections) stores it encrypted and the core puts it in its own environment under that name. A real environment variable set when the core started wins. A plugin that runs in the core's process reads it from `os.environ`.
- **A process plugin gets a credential the app manages only when its manifest lists the name in `secretEnv`** (Section 7.1). These are `GEMINI_API_KEY` and `KOMADIRECTOR_COMFYUI_TOKEN`, whether the user entered the value in the app or set the variable outside it. Declaring an `EnvVarName` setting is not enough, and neither is a name in a job's settings. All other variables of the user's environment still reach your plugin.
- **Never put service/API endpoint URLs in settings**. Settings are saved into project run records and can be reused when opening someone else's project; an untrusted project must never be able to redirect your API key to another host. Pass endpoint URLs via the plugin constructor or a dedicated environment variable instead.
- **The name of an environment variable decides which secret is sent.** Mark such a setting as `EnvVarName`: "Reuse settings" of a saved run then keeps the user's own name instead of the one saved in the project, a preprocessing step runs with another name than your default only after the user saved the step's settings on this computer, and the assistant does not see the names of saved runs. All three look for the mark anywhere in the setting (lists, maps, unions, nested models) and treat the whole top-level setting as one value, so keep other options out of a setting that has a name in it. Do not make the name from another setting: Save settings allows only what the form shows in the setting itself, so a preprocessing step with a name your validator made runs only when that name is your default. Changing upper and lower case or removing spaces around a name is fine. A name can still reach your plugin from a job the assistant or another client starts, so refuse the names the app uses for other services (`komadirector.connections.SECRET_ENV`) in a validator of your settings, as `generate.gemini` does.

---

## 5. Health, Progress, Cancellation, `Result`, and Caching

### `health() -> Health`

Return one of:
- `Health.ok("optional message")` (`HealthStatus.OK`)
- `Health(status=HealthStatus.UNAVAILABLE, message="...")` — missing optional library, missing API key, offline service, or model not downloaded yet.
- `Health(status=HealthStatus.ERROR, message="...")` — broken configuration or invalid state.

Keep `health()` fast and avoid importing heavy libraries (`torch`, `cv2`, `numpy`) at module import time or inside `health()`. Prefer `importlib.util.find_spec("cv2")` in `health()` and lazy-import inside `run()` so core startup memory stays low.

### `Progress` and cancellation

`run(job, settings, progress)` executes on a worker thread.
- Call `progress.report(fraction, message)` regularly (`fraction` is clamped to `0.0..1.0`; WebSocket events are throttled to 0.1 s).
- Call `progress.check_cancelled()` before and between steps (and during retry sleeps). It raises `komadirector.plugins.Cancelled`; let it propagate (or clean up temporary resources and re-raise). You can also poll `progress.cancelled`.

### Output confinement and `Result`

- Write output files **only** inside `job.output_dir`. The core creates a fresh, empty directory for each run and deletes it automatically if the job fails or is cancelled.
- Returning any path outside `job.output_dir` fails the job.
- Return `Result.success(outputs, data=..., seed=..., model=...)` on success, or `Result.failure("clear reason")` on failure. **Never silently fall back to a default** when an input or dependency is missing or invalid.
- Populate `seed` (the seed actually used) and `model` (actual model/service name and version) so every `runs/<job id>.json` record documents provenance (note that remote services and ACP agents may not guarantee identical outputs for the same seed).

### Result caching

The core computes a cache key from:
1. `plugin.id`, `plugin.version`, and `plugin.cache_tag()` (if defined and non-empty),
2. `role`,
3. SHA-256 hashes of input file contents (not file paths) plus non-file input fields (including `intent` and `timing`),
4. validated settings,
5. `seed` (omitted when `uses_seed = False`).

When an earlier succeeded run matches the cache key and its outputs still exist on disk, the core returns that run without calling `plugin.run()`. Raise `version` when the same input and settings give another result; otherwise projects keep getting the earlier one.

---

## 6. Registration and Discovery

Installed plugins execute trusted code in the core or plugin Python environment; install only trusted plugins. The core discovers plugins from four sources (for base sources, first `id` wins; project-local plugins from `komadirector.project_plugins` override base plugins of the same `id` while their project is open; duplicates and load failures are recorded in `registry.problems` without crashing the core):

1. **Built-in factories** passed to `discover(builtin=[...])`.
2. **Installed Python entry points** in group `komadirector.plugins`.
3. **User plugin folder** `<config_dir>/plugins/`:
   - `*.py` modules or packages (subdirectories with `__init__.py`) defining `PLUGINS` or `plugins()`,
   - `*.plugin.json` manifests for `process` and `remote` runners (Section 7).
   - Files and folders starting with `.` or `_` are skipped.
   - A file or package that a manifest in the folder names as the `target` of a `process` plugin is loaded into the core too, with a warning in the log (Section 7.1, "What this does not do").
4. **Project-local plugins** via entry point group `komadirector.project_plugins` (for example `<project>/workflows/` packs), taking precedence over base plugins of the same `id` while that project is open.

A source may return a plugin instance, a plugin class (instantiated with no arguments), a zero-arg callable returning either, or a list/tuple of any of those.

### Packaging with entry points (`pyproject.toml`)

```toml
[project]
name = "komadirector-my-plugin"
version = "0.1.0"
requires-python = ">=3.12"
# Do not depend on komadirector-core; the core loads this package.
dependencies = ["pillow>=11", "pydantic>=2.9"]

[project.entry-points."komadirector.plugins"]
my_plugin = "my_plugin_pkg:plugins"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/my_plugin_pkg"]
```

Where `my_plugin_pkg/__init__.py` exports:

```python
def plugins() -> list[object]:
    return [MyPlugin()]
```

Install into the core's Python environment (e.g. `pip install -e .`) and `komadirector.plugins.discover()` will pick it up automatically.

---

## 7. Runners: `in_process`, `process`, and `remote`

| Runner | When to use | How it is declared |
|---|---|---|
| `in_process` | Lightweight CPU logic or thin HTTP clients sharing core dependencies | Entry point or `*.py` in `<config_dir>/plugins/` |
| `process` | Heavy ML dependencies (`torch`, CUDA, conflicting libraries) or GPU models that should unload when idle | `<name>.plugin.json` with `"runner": "process"` |
| `remote` | Plugin hosted on another machine, GPU server, or container over HTTP | `<name>.plugin.json` with `"runner": "remote"` |

External plugins (`process` and `remote`) stay registered even when offline or unreachable: `health()` returns `unavailable` with the reason, and the core re-describes the plugin on the next use so it recovers automatically.

### 7.1 `process` runner

Create `<config_dir>/plugins/my-model.plugin.json`:

```json
{
  "id": "generate.my-sdxl",
  "runner": "process",
  "python": "C:/venvs/my-sdxl/Scripts/python.exe",
  "target": "my_sdxl.plugin:MySDXLPlugin",
  "pythonPath": ["src"],
  "env": {"HF_HOME": "D:/hf-cache"},
  "idleSec": 300,
  "startTimeoutSec": 120,
  "resource": "gpu"
}
```

- `id` (required): must match the plugin's own `id`.
- `target` (required): `package.module:attr`, `path/to/file.py[:attr]`, or a package folder (without `:attr`, looks for `PLUGINS` or `plugins()`). Relative paths are resolved relative to the manifest's folder.
- `python` (optional): path to the plugin's venv Python (defaults to the core's interpreter). The plugin venv needs `pydantic` (v2); the core automatically puts its own `komadirector` package on `PYTHONPATH`.
- `env` (optional): extra environment variables for the process. In a manifest whose `secretEnv` lists a name of your own, or is empty, its values are **not** treated as credentials and may appear in logs (diagnostic mode), unless the name looks like a secret (`*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*CREDENTIAL*` …) or is listed in `secretEnv`. A manifest without `secretEnv`, or with only names the app manages in it (`GEMINI_API_KEY`, `KOMADIRECTOR_COMFYUI_TOKEN`), keeps the earlier rule: every value of 8 characters or more is treated as a credential.
- `secretEnv` (optional): names of environment variables whose values are credentials, set in `env` or inherited from the core's environment, e.g. `"secretEnv": ["MY_SERVICE_AUTH"]`. Their values, short ones included, are never logged while the plugin is loaded. On Windows names match whatever their case. List names, never values: an invalid entry is reported by position only, and a name that resolves to no variable is itself treated as a credential (except the names the app manages, so that a message can say which key is not set). The plugin panel shows the listed names. A plugin with any entry here counts as external, so the assistant asks before each job on it, also with `network = False`.
- **Credentials the app manages:** the process starts without `GEMINI_API_KEY` and `KOMADIRECTOR_COMFYUI_TOKEN` unless `secretEnv` lists them, e.g. `"secretEnv": ["GEMINI_API_KEY"]`. The core's own API tokens are never passed. The core reads the list when it starts; it never fills the list in, and never takes it from your plugin's replies. `python -m komadirector plugins install` writes a managed name that one of your `EnvVarName` settings has as its default, and tells the user that the plugin will receive it. Installing again keeps an existing list as it is, and says so when the plugin asks for a managed name that is not in it. A manifest without the field gets it as on a first install.
- **What an existing plugin has to change:** if it runs as a process plugin and reads one of those two variables, its manifest must list the name, and KomaDirector must be restarted. Installing again adds the name only if the plugin has an `EnvVarName` setting with that name as its default. A plugin that reads the variable without such a setting (`prompt.gemini-steps` and the three ComfyUI plugins, when they are installed as process plugins) gets nothing from a new install: its users add the name to `secretEnv` by hand. Until then the plugin starts and runs without the variable. When its health message or error contains the variable's name, and the value is set, the core adds that the credential is not passed and what to add where, so name the variable in the message (`GEMINI_API_KEY is not set`).
- **What this does not do:** it gives each plugin only what it needs; it is not a sandbox. A plugin is a program with the user's own rights, can edit its own manifest file, and could look for credentials in other places. A plugin that the core loads into its own process sees every credential. That also happens to a `.py` file or package in the plugins folder that a manifest there names as its `target`, because the core loads each of them from that folder as well (Section 6). Nothing is skipped; each time the core discovers the plugins (once per run, when they are first needed), it logs one warning for each such file or package, with the plugin's `id`. A target that reaches the file through a link may go without one. Start its name with `_` (`"target": "_my_model.py:Plugin"`) or keep it outside the plugins folder, so that only the plugin's process loads it. Tell your users to install only plugins they trust.
- `idleSec` (default `300`, `0` disables): unloads the subprocess after being idle to free VRAM.
- **Programs your plugin starts end with it.** Whenever the plugin's process ends (idle unload, unloading, a restart after a changed connection, a crash, quitting the app), the core ends every program it started that still runs. The process is told to exit first and has 5 seconds; a run in progress may get no chance to clean up. On Windows the programs also end when the core itself crashes (except for a crash in the moment in which it starts the plugin: that can leave the plugin's process behind, suspended); on Linux and macOS they may stay in that case. If the system refuses what this needs, the plugin still works, but programs it started may stay longer than the plugin, and the log has a warning.
    - A server that several plugins share, or that should keep running, has to be started outside the plugin: by the user, or as a service. The plugin only connects to it.
    - A program that leaves the plugin's process tree on purpose is not followed, and nobody ends it: one started with `CREATE_BREAKAWAY_FROM_JOB` on Windows (together with `CREATE_NO_WINDOW` or `DETACHED_PROCESS`, because the plugin's console ends with the plugin), or in a session or process group of its own on Linux and macOS.
    - If `python` names a launcher, it has to keep running as long as the real Python: when it ends, the plugin counts as ended.
- `resource` (optional): overrides the plugin's `resource` attribute.
- **Network use:** `describe` carries your plugin's `network` attribute as the optional field `network`. Declare `network = False` if jobs stay on the device, `network = True` if they may not (Section 2). **Updating a plugin while the core runs:** a job of the assistant that started without the user agreeing to an external job (in Auto, through Always allow, or allowed on a card that did not say external) runs only if the plugin is still what made it local: the same `network = False`, the same job pool, and still no setting that names a secret or has an unknown `x-...` hint. If one of these changed, the job is not run. It fails with a message that the plugin changed and that it can be started again, the core reads the new description, and the next start asks the user with the external mark. Jobs the user starts in the app, and jobs the user allowed as external, run after such an update. A plugin whose flag, pool or settings differ from one look to the next contradicts its own description: it counts as external, so the assistant asks, until the user unloads it and it is described afresh.
- **Editable workflow packs:** a pack that the assistant edited or created without an approval card (Auto, or an earlier Always allow) is written, but the core refuses its jobs until the user confirmed the pack once in the app. Your plugin does nothing for this. What the user allowed on a card is trusted, so the `diff.lines` of your `validate_workflow_edit` must show every change in full: never cut a value, and say so in the line if something cannot be shown. `contents` of `check_workflow_safety` does the same for the whole pack in the confirmation dialog.
- **Replacing a plugin:** when a job of the assistant is submitted, the core compares the plugin with the one its card was shown for. If a project plugin of the same id has taken its place, or a local workflow pack that runs in the core's process has been edited, the job is refused and can be asked for again. So it is when the pack of a remote plugin has been edited or reverted in this app, or may have been because the server's answer was lost. An edit that somebody else makes on the server is not noticed. A job already in the queue keeps the plugin that was approved. In the core's process it runs the approved content, also after a reload, if the plugin makes a new instance when its pack is written, as the bundled ComfyUI plugin does; a plugin that changes its own instance runs the edited content. On a remote server the job runs the pack the server has when it starts, so the assistant asks before each edit of such a pack, in Auto and under Always allow too. Restarting or updating a process plugin does not end an approval by itself; the rule above decides.
- **What this check does not do:** a plugin is code the user chose to install, and `network` is its own statement. The check guards against a statement that is missing or has changed, and against updates. It does not stop a plugin that states something false or changes its behaviour while it runs, and it blocks no network access. Tell your users to install only plugins they trust.
- **Protocol:** The core runs `python -m komadirector.plugins.host <target> --id <id>` (no console window on Windows) and speaks JSON lines on stdin/stdout (`describe`, `health`, `validate`, `run`, `cancel`, `exit`, and `validateLocal` and `runLocal` for a job that must stay on this computer). Anything your plugin writes with `print()` is redirected to `stderr` so it cannot corrupt the protocol. Health and validation requests are answered while a run is in progress; runs execute one at a time per process.

### 7.2 `remote` runner and `create_plugin_server`

Wrap any `Plugin` object in a FastAPI app with `komadirector.plugins.server.create_plugin_server`:

```python
import uvicorn
from komadirector.plugins.server import create_plugin_server
from my_plugin_pkg import MyPlugin

app = create_plugin_server(
    MyPlugin(),
    token_env="MY_PLUGIN_TOKEN",     # or token="..." ; fail-closed Bearer auth on every route
    max_file_bytes=256 * 1024 * 1024,
    max_job_bytes=1024 * 1024 * 1024,
    max_files=32,
    job_ttl_sec=3600.0,
    job_timeout_sec=1800.0,          # wire v2 per-job timeout (None disables)
    upload_timeout_sec=300.0,        # wire v2 per-chunk idle upload timeout (None disables)
)

if __name__ == "__main__":
    # Bind to loopback by default; if exposing over a network, use TLS/SSH/VPN to protect bearer tokens.
    uvicorn.run(app, host="127.0.0.1", port=8700)
```

Point the core at the server with `<config_dir>/plugins/my-remote.plugin.json`:

```json
{
  "id": "generate.my-remote",
  "runner": "remote",
  "url": "http://127.0.0.1:8700",
  "tokenEnv": "MY_PLUGIN_TOKEN",
  "timeoutSec": 30,
  "pollSec": 0.25,
  "jobTimeoutSec": 1800,
  "maxFileBytes": 268435456,
  "maxJobBytes": 1073741824,
  "resource": "remote"
}
```

- `tokenEnv` is an environment variable **name**, never the secret token itself.
- **Wire protocol v1 and v2:** `create_plugin_server` serves both v1 and v2 by default. `GET /describe` keeps `"wireVersion": "1"` for compatibility with v1-only cores and advertises `"wireVersions": ["1", "2"]` so modern cores negotiate **wire v2**.
  - **v1:** `POST /jobs` sends JSON with base64-encoded `files`; `GET /jobs/{id}` returns base64 `result.files`.
  - **v2:** `POST /jobs` sends `multipart/form-data` (JSON `payload` field + streamed `files` parts); `GET /jobs/{id}` returns metadata with relative `/jobs/{id}/outputs/{i}` URLs downloaded via `GET /jobs/{id}/outputs/{i}` (streamed, confined to the job output folder, protected by the same Bearer token).
- **Routes:** `GET /describe`, `GET /health`, `POST /validate`, `POST /jobs`, `GET /jobs/{id}`, `GET /jobs/{id}/outputs/{i}`, `POST /jobs/{id}/cancel`, `DELETE /jobs/{id}` (defers folder deletion until active downloads close).
- **Without settings:** a description must have a `settingsSchema` that is a JSON object. A plugin without settings sends `{"type": "object", "properties": {}}` (`create_plugin_server` and the process host do this for you); with a missing or unusable schema the plugin is unavailable, and its reason says what is wrong.

---

## 8. Licences and Responsible Use

Declare `model_licence = ModelLicence(...)` on the plugin class and import `ModelLicence` from
`komadirector.plugins`. For a model or hosted service, give its licence or terms name and an absolute
HTTP(S) URL to the author's terms. If the author's model card and repository tags disagree, follow the
author's wording in the model card. Set `non_commercial`, `no_service_use`, and `attribution_required`
when the source establishes them. Leave uncertain flags unset so they serialize as `null`.

Use `ModelLicence(status="none")` for plugins with no model or service. Use
`ModelLicence(status="unknown")` when the model or its terms cannot be verified. A plugin with
configurable models can declare its default and override it for a particular run by putting
`licence.to_json()` under `DATA_MODEL_LICENCE` in `Result.data`. This is also how a plugin reports an
unknown licence after a user selects unverified weights. Record the actual model in `Result.model`.
The API exposes `modelLicence` on plugins and run records. Cached outputs retain the original run's
declaration, and records written before this feature have no snapshot.

Only the standalone plugins under `examples/` use the MIT License. KomaDirector is positioned as a work tool for rights holders (`docs/plan.md` §8). Plugins submitted to or recommended by this repository must follow these rules:

1. **Never commit, bundle, or mirror model weights.** Download weights from the official upstream source only on first real use (never during unit tests), and present the weights licence to the user before downloading.
2. **Permissive defaults only.** Default and recommended models must use permissive licences (Apache-2.0, MIT). Non-commercial weights must be clearly labelled as non-commercial and must not be set as defaults or gap-routing recommendations.
3. **GPL isolation.** Never import GPL-licensed Python libraries into a plugin shipped with KomaDirector. Connect to GPL tools (such as ComfyUI or GPL `ffmpeg` builds) as separately installed external programs over HTTP or a process boundary.
4. **No infringement-oriented features.** Do not build plugins for scraping or importing from comic sites, or for watermark/signature removal.
5. **Clean test assets.** Use synthetic/procedural images (such as `komadirector_fake.sample.draw_page()`) or self-made permitted images in tests and demos. Never pass third-party artwork with AI-derivation restrictions to AI plugins.

---

## 9. Testing Your Plugin

Every plugin should have:
1. **Contract and unit tests** (fast, offline, deterministic):
   - `check_plugin(plugin)` succeeds.
   - `default_settings(plugin)` is not `None` (unless a field is intentionally required) and `validate_settings(plugin, {"unknown": 1})` raises `ValidationError`.
   - `health()` returns `HealthStatus.OK` (or `UNAVAILABLE` with a clear message when an optional env var/service is absent).
   - `run()` writes all outputs inside `job.output_dir`, reports progress, honours `Progress(cancel_event=...)` by raising `Cancelled`, returns `Result.failure(...)` cleanly on errors, and is deterministic for a fixed seed (when `uses_seed = True`).
2. **Integration tests with the Core API and fakes:**
   - Use `komadirector_fake.sample.draw_page()` or small Pillow images (`64×48`) for inputs.
   - Start an in-memory core app with `fastapi.testclient.TestClient(create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), state=CoreState(plugins=registry)))` and send `Authorization: Bearer t` plus `X-Project-Opening` on project mutations (see [`examples/plugins/generate-tint/tests/test_example_tint.py`](../examples/plugins/generate-tint/tests/test_example_tint.py) for a working example) so your plugin runs through `POST /jobs`, `GET /jobs/{id}`, and `GET /runs` alongside the fake plugins for other roles.
3. **Runner tests (if supporting `process` or `remote`):**
   - Write a temporary `.plugin.json` manifest and load it with `komadirector.plugins.runners.load_manifest(path)`.
   - For remote plugins, serve with `create_plugin_server(plugin, token="...")` on an ephemeral `127.0.0.1` port in a background `uvicorn.Server` thread and verify `RemotePlugin` negotiates wire v2 and completes a job.
4. **Live AI tests:** Mark tests that call real external services or models with `@pytest.mark.live_ai` and skip them unless `KOMADIRECTOR_LIVE_AI=1` (and required API keys) are set.

---

## 10. Example Plugins in This Repository

Two minimal, self-contained third-party example plugins live outside the shipped `plugins/` set under [`examples/plugins/`](../examples/plugins/):

- [`examples/plugins/generate-tint/`](../examples/plugins/generate-tint/) (`generate.example-tint`): an installable `generate` package with a `komadirector.plugins` entry point, supporting `two_references`, `mask`, `intent`, `key_timing`, preview settings (`x-komadirector-preview`), optional `EnvVarName` secret validation, and full Core API integration tests.
- [`examples/plugins/evaluate-contrast/`](../examples/plugins/evaluate-contrast/) (`evaluate.example-contrast`): a minimal `evaluate` package returning `score`, `comment`, and `checklist` verdicts, plus `server.py` demonstrating `create_plugin_server` (wire v2 + Bearer token) and sample `process` / `remote` runner manifests.
