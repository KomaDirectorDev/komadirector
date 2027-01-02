# Project file format (`project.json`)

This is the specification of a KomaDirector project folder and its `project.json`, **format v11**
(`CURRENT_VERSION` in `core/src/komadirector/project/migrations.py`). It is for anyone who reads or writes a
project outside the core: other tools, importers, the assistant, a later Rust or Tauri part.

- **Source of truth:** the pydantic models in `core/src/komadirector/project/model.py`. This document and the
  schema follow them; where they disagree, the models win and this document is wrong.
- **JSON Schema:** [`core/project.schema.json`](../core/project.schema.json) (JSON Schema 2020-12), generated
  from the models. It checks the shape of a v11 file: types, required keys, ranges, enumerations, and that no
  unknown key appears. Rules that span fields (see "Rules the schema does not check") are checked only by the
  core.
- **Regenerate** after changing a model: `python -m komadirector project-schema` in `core/` (with the core's
  Python environment). `core/tests/test_project_schema.py` fails while the committed schema is stale, and it
  checks the example below against both the schema and the models.

## Project folder

```
<project>/
  project.json   the project (this document)
  cuts/          the project's copies of the imported cut images: c<NNN>.<ext>; never modified
  derived/       preprocessing results: derived/<cut id>_<step id>_<run id>.<ext> (FR-11)
  gaps/          per-gap files, such as masks: gaps/<after>~<before>/masks/<sha256[:32]>.png
  pages/         the project's copies of imported source pages for split editing: p<NNN>.<ext> (FR-3)
  runs/          one record per job, runs/<job id>.json, and its outputs in runs/<job id>/;
                 assistant change records in runs/assistant/<id>.json
  cache/thumbs/  thumbnails; may be deleted at any time, they are made again
  renders/       render timelines handed to a render plugin, and exported videos
```

The core creates every folder when it creates a project and makes any missing one again when it opens it.
It writes `project.json` atomically (a temporary file in the same folder, then a replace), as UTF-8 JSON with
two-space indentation and a final newline, and never writes keys whose value is `null`.

## Paths

Every path stored in `project.json` (`src`, `derived`, `output`, `outputs`, `chosen`, a key's `source` when its
`kind` is `output`, a clip's `path`, a timeline `ref` that is not a cut id) is **relative to the project
folder**, uses forward slashes, and never starts with a drive or `/` and never contains `..`. A project
therefore still opens after its folder is moved or copied ([`AGENTS.md`](../AGENTS.md), principle 5). Original images (`cuts/`,
`pages/`) are never modified; everything made from them goes to `derived/`, `gaps/` or `runs/`.

## Fields

JSON keys are camelCase. "Optional" means the key may be left out; the default applies then. A key whose
type allows `null` and whose default is `null` is left out when the core writes the file. Unknown keys are
an error everywhere (except inside the free-form `settings` objects of runs and preprocessing steps, which
hold a plugin's settings).

### Project (top level)

| Key | Type | Required | Meaning |
|---|---|---|---|
| `version` | integer | yes | Format version, `11`. An older file is migrated when it is opened; a newer one is refused. |
| `settings` | `ProjectSettings` | no | Canvas and frame rate. |
| `cuts` | `Cut[]` | no | The cuts in reading (playback) order. Ids are unique. |
| `gaps` | `Gap[]` | no | Root gaps, one per pair of cuts at most, each the root of a key tree. |
| `timeline` | `TimelineItem[]` | no | The timeline, in playback order. |
| `keys` | `Key[]` | no | Accepted keys: cuts or run outputs placed inside a gap. Ids are unique. |
| `pages` | `Page[]` | no | Source pages imported for segmentation and split editing (FR-3). |

### ProjectSettings

| Key | Type | Default | Meaning |
|---|---|---|---|
| `width` | integer > 0 | 1080 | Canvas width in pixels. |
| `height` | integer > 0 | 1920 | Canvas height in pixels. |
| `fps` | integer > 0 | 30 | Frames per second; every `…Frames` value counts these frames. |

### Cut

| Key | Type | Required | Meaning |
|---|---|---|---|
| `id` | string | yes | Cut id, `c<NNN>` for imported cuts; never reused while a file of that number exists. |
| `src` | path | yes | The project's copy of the original image, under `cuts/`. Never modified. |
| `name` | string | no | Display name, usually the original file name. |
| `derived` | path | no | The image used in place of `src`: the output of the last enabled preprocessing step. |
| `preprocess` | `PreprocessStep[]` | no | The cut's ordered preprocessing pipeline (FR-11). Step ids are unique per cut. |

### PreprocessStep

| Key | Type | Required | Meaning |
|---|---|---|---|
| `id` | string | yes | Step id, unique within the cut. |
| `pluginId` | string | yes | The `preprocess` plugin's id. |
| `settings` | object | no | The plugin's settings (its own schema). |
| `enabled` | boolean | no (`true`) | A disabled step is skipped. |
| `output` | path | no | The output under `derived/` of the last run of this step. |
| `runId` | string | no | The run that produced `output` (`runs/<run id>.json`). |

### Gap

A gap lies between two keys: `after` and `before` are cut ids for a root gap, and cut or key ids for a child
gap. A root gap belongs to its pair of cuts: it is *active* while the two cuts are adjacent in `cuts`, and
after a reorder it is kept but inactive, with its tree, and becomes active again if the pair is adjacent
again. Accepting a chosen candidate as a key splits the gap into two child gaps, `<key id>:left` and
`<key id>:right`.

| Key | Type | Required | Meaning |
|---|---|---|---|
| `id` | string | no | Gap id: `<after>:<before>` for a root gap, `<key id>:left` / `<key id>:right` for a child. |
| `parentId` | string | no | The parent gap's id; absent on a root gap. |
| `after`, `before` | string | yes | The keys at either end (cut or key ids). |
| `leftKey`, `rightKey` | string | no | The end keys recorded when the gap was split. |
| `pairNote` | `boils` \| `drifts` \| `ok` | no | The author's note on how the pair plays. |
| `gapClass` | `GapClassInfo` | no | The gap's class. |
| `transition` | `cut` \| `fade` \| `zoom` | no | Root gaps only: the timeline plays this transition into cut `before` instead of the gap's frames, which are kept. |
| `prompt` | `Prompt` | no | The gap's prompt text. |
| `intent` | `Intent` | no | The author's structured intent; a split copies it into the children. |
| `intentKeyIds` | (string \| null)[] | no | Optional key links, one per `intent.steps` entry, in the same order. |
| `runs` | `Run[]` | no | A summary of the gap's `generate` and `motion` runs; the full records are in `runs/`. |
| `chosen` | path[] | no | Chosen candidates (stills), in playback order (FR-9). |
| `clip` | `GapClip` | no | The video clip that fills the gap (FR-15); dropped when a key splits the gap. |
| `children` | `Gap[]` | no | The two child gaps after a split, or none. |

### Prompt, GapClassInfo, Intent, Run

| Object | Key | Type | Meaning |
|---|---|---|---|
| Prompt | `text` | string (default `""`) | The prompt. |
| Prompt | `by` | string | Absent when the author wrote `text`; otherwise the plugin, `<id>@<version>`. |
| Prompt | `negative` | string (default `""`) | What must not appear in the generated frames (format v11). |
| GapClassInfo | `value` | `same-shot` \| `cut` \| `large-motion` | The class. |
| GapClassInfo | `by` | string | Absent when the author set it; otherwise the classifying plugin, `<id>@<version>`. |
| GapClassInfo | `runId` | string | The run that computed it. |
| Intent | `description` | string | Free-text description of the scene. |
| Intent | `steps` | `{at, text}[]` | Timed beats in order: `at` in 0–1 (0 = key A, 1 = key B), `text` non-empty. |
| Intent | `camera` | string | Camera work. |
| Intent | `keep`, `avoid` | string[] | What must stay as it is; what must not appear. |
| Run | `plugin` | string (required) | `<id>@<version>`. |
| Run | `settings` | object | The run's full settings. |
| Run | `seed` | integer | The seed used. |
| Run | `outputs` | path[] | The run's output files. |
| Run | `elapsedSec` | number ≥ 0 | Run time in seconds. |

### GapClip and ClipUpscale

| Key | Type | Required | Meaning |
|---|---|---|---|
| `path` | path | yes | The clip file, an output of a `motion` run of this gap: GIF, WebP, MP4 or WebM. |
| `plugin` | string | no (yes in `upscaled`) | The plugin that made it, `<id>@<version>`. |
| `runId` | string | no | Its run. |
| `frames`, `fps`, `width`, `height` | integer > 0 | no | As the plugin reported them; absent when it did not. |
| `upscaled` | `ClipUpscale` | no | `GapClip` only: an enlarged copy of the clip, an output of an `upscale` run made from it, that export plays instead. Same keys as `GapClip`, without `upscaled`. |

### Key

| Key | Type | Required | Meaning |
|---|---|---|---|
| `id` | string | yes | Key id, `k<NNNN>`. |
| `kind` | `cut` \| `output` | no (`output`) | What `source` names. |
| `source` | string | yes | A cut id (`kind` `cut`), or the path of the accepted run output (`kind` `output`). |
| `runId` | string | no | The run that made the output. |
| `parentGapId` | string | no | The gap this key splits. |
| `depth` | integer ≥ 0 | no (0) | Depth in the key tree: 0 inside a root gap. |
| `timeFrames` | integer ≥ 0 | no (0) | The key's frame offset from the start of the gap it splits; 0 while it is unset: a build places it when another key of the same gap has an offset, and otherwise the key follows the images. A build moves a key later when the images before it need more frames ([plan §7](plan.md#7-video-production-flow), rule 5). |

### TimelineItem

| Key | Type | Required | Meaning |
|---|---|---|---|
| `ref` | string | yes | Image items: a cut id or the path of a chosen candidate. Clip items: the gap clip's `path`. |
| `durationFrames` | integer > 0 | yes | How long the item plays. |
| `kind` | `image` \| `clip` | no (`image`) | The item type (format v10). |
| `motion` | string | no (`static`) | Image items: camera motion preset (`static`, `zoom_in`, `pan_rtl`, `tilt_down`, …); renderers ignore names they do not know. Always `static` on a clip item. |
| `transition` | string | no (`cut`) | How the item starts: `cut`, `fade`, … |
| `focus` | `[x, y]` in 0–1 | no | Image items: the point the camera motion centres on, as fractions of the image; absent means the centre. |
| `fit` | `contain` \| `cover` | clip items | How the clip fills the canvas. Absent on image items. |
| `retime` | `stretch` \| `hold` | clip items | `stretch` spreads every frame over the duration; `hold` plays at the clip's fps and holds the last frame. Absent on image items. |
| `timeFrames` | integer ≥ 0 | no | The item's start. Derived: the core always recomputes it as the sum of the durations before it. |
| `edited` | field names | no | The properties the author set (`durationFrames`, `motion`, `focus`, `transition`, `fit`, `retime`), each at most once. Setting the length of a gap adds `durationFrames` to the items that share it evenly, or only to the last item where the author trimmed some. A rebuild keeps them, or reports those it cannot keep. |

### Page and PageSplit

| Key | Type | Required | Meaning |
|---|---|---|---|
| `id` | string | yes | Page id, `p<NNN>`, unique. |
| `src` | path | yes | The project's copy of the source page, under `pages/`. Never modified. |
| `name` | string | no | Display name. |
| `width`, `height` | integer > 0 | yes | Upright pixel size of the page. |
| `plugin` | string | no | The segmentation plugin that made the splits, `<id>@<version>`. |
| `runId` | string | no | Its run. |
| `splits` | `PageSplit[]` | no | Cut polygons on the page. |
| `splits[].polygon` | `[x, y][]` (≥ 3) | yes | Vertices in upright page pixels, inside the page. |
| `splits[].cutId` | string | no | The cut made from this split. |

## Rules the schema does not check

The core refuses a file that breaks one of these (`Project` and its validators in `model.py`):

- Paths follow "Paths" above.
- Cut ids, key ids, gap ids and page ids are unique; at most one root gap per pair of cuts.
- A `cut` key's `source` is a known cut id; a gap's `after` and `before` are known cut or key ids and differ.
- A child gap's `parentId` is its parent's `id`.
- A clip item has `fit` and `retime` and no `focus`, a `motion` other than `static`, or `motion` / `focus` in
  `edited`; an image item has neither `fit` nor `retime`, nor them in `edited`.
- A split's vertices are pairs of finite numbers inside the page; its `cutId` is a known cut, used by at most
  one split.

Some rules are checked when the core changes the project rather than when it reads the file, for example
that an output key's parent split exists (`Project.key_tree_problems()`) or that a clip comes from a motion run
of its gap.

## What is not stored here

- **Run records** (FR-19): every job writes `runs/<job id>.json` with the plugin id and version, full
  settings, seed, input hashes, outputs, timings and versions. `Gap.runs` only summarises them. Their own
  format is `RECORD_VERSION` in `core/src/komadirector/runs.py`.
- **Evaluations** (FR-13) are read from the run records of `evaluate` jobs; `project.json` stores none.
- **Thumbnails** live in `cache/thumbs/` and can be deleted.
- **Secrets** (API keys) are never stored in a project, nor in a run's settings: a setting names the
  environment variable that holds the secret ([`AGENTS.md`](../AGENTS.md), principle 7).
- **App state** such as recent projects, UI layout and assistant threads lives in the user's config folder.

## Version history

| Version | Change |
|---|---|
| 1 | `settings`, `cuts`, root `gaps` (`prompt`, `runs`, `chosen`), `timeline`. |
| 2 | Key tree: `keys`; gaps get `id`, `parentId`, `leftKey`, `rightKey`, `children`, `intent`; timeline items get `timeFrames`. |
| 3 | A text `intent` becomes the structured `Intent`; keys record `kind`; optional `pairNote`. |
| 4 | Optional `intentKeyIds`, aligned with `intent.steps`. |
| 5 | `pages` for split editing (FR-3). |
| 6 | `Cut.preprocess` (FR-11). |
| 7 | Optional `Gap.gapClass` and `Gap.transition`. |
| 8 | Optional timeline `focus` and `edited` (FR-14). |
| 9 | Optional `Gap.clip` (FR-15). |
| 10 | Clip timeline items (`kind`, `fit`, `retime`) and the optional `Gap.clip.upscaled`. |
| 11 | The negative prompt, `Gap.prompt.negative`. |

## Migrations

Opening a project migrates an older `project.json` in memory, one version at a time
(`MIGRATIONS[n]` turns a v`n` document into v`n+1`); the file changes only on the next write of `project.json`. A version newer
than `CURRENT_VERSION` is refused, so an older app never overwrites a newer project.

## Checks when saving and opening

A save first checks the document as the loader does. A project that could not be opened again is not written:
the change fails with an error and the last saved file stays.

Opening refuses a damaged `project.json`, with one exception. Older versions could save an image with
`durationFrames` 0 when a key was too early for the images before it. Such a project is repaired in memory:
each image of 0 frames in a gap with a timed key gets one frame, and the keys after it move with their images, so
that every key's offset agrees with the repaired timeline. A key without an offset, or one made or moved after the
last build, keeps what it has. If the loader refuses the result, the keys get the smallest offsets that fit instead.
All other durations, edits, images and texts stay. The result must pass the whole check of the loader, and 0 frames
anywhere else are still refused. As with a migration, the file changes only on the next write and no backup copy is
made.

## Changing the format

1. Change the models in `model.py` and bump `CURRENT_VERSION`.
2. Add the step to `MIGRATIONS` in `migrations.py`, even when it only changes the version number.
3. Add a test that migrates and opens a real document of the previous version (for example a fixture written
   by the previous core, such as `core/tests/fixtures/project-v10/`).
4. Regenerate `core/project.schema.json` (`python -m komadirector project-schema`), update this document (the
   fields, the example and the version history) and record the change in `docs/plan.md` §6.

## Example

A v11 project with three cuts: a preprocessed cut, a gap split by an accepted key, a gap filled by a clip with
an upscaled copy, and a source page whose split made cut `c003`. The test checks that it is valid and that
the core writes it back exactly as shown.

```json
{
  "version": 11,
  "settings": {"width": 1080, "height": 1920, "fps": 30},
  "cuts": [
    {
      "id": "c001",
      "src": "cuts/c001.png",
      "name": "page1-panel1.png",
      "derived": "derived/c001_s1_3f9a1c0d2e4b.png",
      "preprocess": [
        {
          "id": "s1",
          "pluginId": "preprocess.bubbles-heuristic",
          "settings": {},
          "enabled": true,
          "output": "derived/c001_s1_3f9a1c0d2e4b.png",
          "runId": "3f9a1c0d2e4b"
        }
      ]
    },
    {"id": "c002", "src": "cuts/c002.png", "name": "page1-panel2.png", "preprocess": []},
    {"id": "c003", "src": "cuts/c003.png", "preprocess": []}
  ],
  "pages": [
    {
      "id": "p001",
      "src": "pages/p001.png",
      "name": "page2.png",
      "width": 1200,
      "height": 1800,
      "plugin": "segment.opencv@1.0.0",
      "runId": "5e6f7a8b9c0d",
      "splits": [
        {"polygon": [[0, 0], [1200, 0], [1200, 900], [0, 900]], "cutId": "c003"},
        {"polygon": [[0, 900], [1200, 900], [1200, 1800], [0, 1800]]}
      ]
    }
  ],
  "keys": [
    {
      "id": "k0001",
      "kind": "output",
      "source": "runs/a1b2c3d4e5f6/candidate_00.png",
      "runId": "a1b2c3d4e5f6",
      "parentGapId": "c001:c002",
      "depth": 0,
      "timeFrames": 0
    }
  ],
  "gaps": [
    {
      "id": "c001:c002",
      "after": "c001",
      "before": "c002",
      "leftKey": "c001",
      "rightKey": "c002",
      "gapClass": {"value": "same-shot", "by": "prompt.gap-class@1.0.0", "runId": "7c41d09a5b2e"},
      "prompt": {"text": "she turns toward the window", "by": "prompt.template@1.0.0", "negative": "speech bubbles"},
      "intent": {
        "description": "she turns toward the window",
        "steps": [{"at": 0.5, "text": "head turned halfway"}],
        "camera": "static",
        "keep": ["red scarf"],
        "avoid": ["text"]
      },
      "intentKeyIds": ["k0001"],
      "runs": [
        {
          "plugin": "generate.gemini@1.0.0",
          "settings": {"model": "example"},
          "seed": 42,
          "outputs": ["runs/a1b2c3d4e5f6/candidate_00.png", "runs/a1b2c3d4e5f6/candidate_01.png"],
          "elapsedSec": 12.3
        }
      ],
      "chosen": ["runs/a1b2c3d4e5f6/candidate_00.png"],
      "children": [
        {
          "id": "k0001:left",
          "parentId": "c001:c002",
          "after": "c001",
          "before": "k0001",
          "prompt": {"text": "", "negative": ""},
          "intent": {
            "description": "she turns toward the window",
            "steps": [{"at": 0.5, "text": "head turned halfway"}],
            "camera": "static",
            "keep": ["red scarf"],
            "avoid": ["text"]
          },
          "intentKeyIds": [],
          "runs": [],
          "chosen": [],
          "children": []
        },
        {
          "id": "k0001:right",
          "parentId": "c001:c002",
          "after": "k0001",
          "before": "c002",
          "prompt": {"text": "", "negative": ""},
          "intent": {
            "description": "she turns toward the window",
            "steps": [{"at": 0.5, "text": "head turned halfway"}],
            "camera": "static",
            "keep": ["red scarf"],
            "avoid": ["text"]
          },
          "intentKeyIds": [],
          "runs": [],
          "chosen": [],
          "children": []
        }
      ]
    },
    {
      "id": "c002:c003",
      "after": "c002",
      "before": "c003",
      "pairNote": "ok",
      "prompt": {"text": "", "negative": ""},
      "intentKeyIds": [],
      "runs": [
        {
          "plugin": "motion.example@0.1.0",
          "settings": {},
          "seed": 7,
          "outputs": ["runs/0d9e8f7a6b5c/clip.mp4"],
          "elapsedSec": 48.0
        }
      ],
      "chosen": [],
      "clip": {
        "path": "runs/0d9e8f7a6b5c/clip.mp4",
        "plugin": "motion.example@0.1.0",
        "runId": "0d9e8f7a6b5c",
        "frames": 48,
        "fps": 24,
        "width": 540,
        "height": 960,
        "upscaled": {
          "path": "runs/9a8b7c6d5e4f/clip.mp4",
          "plugin": "upscale.example@0.1.0",
          "runId": "9a8b7c6d5e4f",
          "frames": 48,
          "fps": 24,
          "width": 1080,
          "height": 1920
        }
      },
      "children": []
    }
  ],
  "timeline": [
    {
      "ref": "c001",
      "durationFrames": 60,
      "motion": "zoom_in",
      "transition": "fade",
      "focus": [0.4, 0.3],
      "timeFrames": 0,
      "edited": ["durationFrames", "focus"],
      "kind": "image"
    },
    {
      "ref": "runs/a1b2c3d4e5f6/candidate_00.png",
      "durationFrames": 20,
      "motion": "static",
      "transition": "cut",
      "timeFrames": 60,
      "edited": [],
      "kind": "image"
    },
    {
      "ref": "c002",
      "durationFrames": 60,
      "motion": "static",
      "transition": "cut",
      "timeFrames": 80,
      "edited": [],
      "kind": "image"
    },
    {
      "ref": "runs/0d9e8f7a6b5c/clip.mp4",
      "durationFrames": 48,
      "motion": "static",
      "transition": "cut",
      "timeFrames": 140,
      "edited": [],
      "kind": "clip",
      "fit": "contain",
      "retime": "stretch"
    },
    {
      "ref": "c003",
      "durationFrames": 60,
      "motion": "static",
      "transition": "cut",
      "timeFrames": 188,
      "edited": [],
      "kind": "image"
    }
  ]
}
```
