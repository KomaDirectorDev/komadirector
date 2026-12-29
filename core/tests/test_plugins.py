from __future__ import annotations

import importlib.metadata
import sys
import textwrap
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from pydantic import BaseModel, Field

from komadirector import plugins as pl
from komadirector.plugins import registry as reg

# ------------------------------------------------------------------ a fake plugin


class BlendSettings(BaseModel):
    weight: float = Field(0.5, ge=0, le=1)


class FakeBlend:
    """Blends A and B: the smallest real `generate` plugin."""

    id = "generate.fake-blend"
    version = "1.0.0"
    role = pl.Role.GENERATE
    capabilities = frozenset({"two_references"})
    settings_schema = BlendSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: BlendSettings, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.GenerateInput)
        outputs = []
        for i in range(job.input.count):
            progress.check_cancelled()
            with Image.open(job.input.cut_a) as a, Image.open(job.input.cut_b) as b:
                out = Image.blend(a.convert("RGB"), b.convert("RGB").resize(a.size), settings.weight)
            path = job.output_dir / f"{i}.png"
            out.save(path)
            outputs.append(path)
            progress.report((i + 1) / job.input.count, f"{i + 1}/{job.input.count}")
        return pl.Result.success(outputs, seed=job.seed, model="fake-blend@1")


class FakePrompt:
    id = "prompt.fake-template"
    version = "0.1"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema = BlendSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.success(data={"prompt": "a transition"})


# ------------------------------------------------------------------ contract


def test_a_fake_plugin_runs_through_the_contract(tmp_path: Path) -> None:
    for name, color in (("a.png", (255, 0, 0)), ("b.png", (0, 0, 255))):
        Image.new("RGB", (64, 64), color).save(tmp_path / name)
    out = tmp_path / "out"
    out.mkdir()
    job = pl.Job(
        id="j1",
        input=pl.GenerateInput(cut_a=tmp_path / "a.png", cut_b=tmp_path / "b.png", count=2),
        output_dir=out,
        seed=7,
    )
    reports: list[tuple[float, str]] = []
    plugin = pl.check_plugin(FakeBlend())
    result = plugin.run(job, BlendSettings(), pl.Progress(lambda f, m: reports.append((f, m))))
    assert result.ok and result.seed == 7
    assert [p.name for p in result.outputs] == ["0.png", "1.png"]
    with Image.open(result.outputs[0]) as im:
        r, g, b = im.getpixel((0, 0))  # type: ignore[misc]
        assert abs(r - 128) <= 1 and g == 0 and abs(b - 128) <= 1
    assert reports == [(0.5, "1/2"), (1.0, "2/2")]
    assert job.role is pl.Role.GENERATE


def test_cancellation_stops_the_plugin(tmp_path: Path) -> None:
    for name in ("a.png", "b.png"):
        Image.new("RGB", (8, 8)).save(tmp_path / name)
    cancel = threading.Event()
    cancel.set()
    job = pl.Job(
        id="j",
        input=pl.GenerateInput(cut_a=tmp_path / "a.png", cut_b=tmp_path / "b.png"),
        output_dir=tmp_path,
    )
    with pytest.raises(pl.Cancelled):
        FakeBlend().run(job, BlendSettings(), pl.Progress(cancel_event=cancel))


def test_progress_clamps() -> None:
    seen: list[float] = []
    p = pl.Progress(lambda f, _m: seen.append(f))
    p.report(-1)
    p.report(2)
    assert seen == [0.0, 1.0]
    assert not p.cancelled


def test_result_helpers() -> None:
    assert pl.Result.failure("offline").model_dump()["error"] == "offline"
    assert pl.Result.success().ok


def test_every_role_has_an_input_model() -> None:
    assert set(pl.ROLE_INPUTS) == set(pl.Role)


def broken(**changes: Any) -> object:
    obj = FakeBlend()
    for k, v in changes.items():
        setattr(obj, k, v)
    return obj


@pytest.mark.parametrize(
    ("obj", "message"),
    [
        (broken(id="Generate.Blend"), "bad plugin id"),
        (broken(id="blend"), "bad plugin id"),
        (broken(id="prompt.blend"), "must start with its role"),
        (broken(role="paint"), "unknown role"),
        (broken(version=""), "version"),
        (broken(capabilities={"Mask"}), "capabilities"),
        (broken(capabilities=["mask"]), "capabilities"),
        (broken(settings_schema=dict), "settings_schema"),
        (object(), "lacks"),
    ],
)
def test_check_plugin_rejects(obj: object, message: str) -> None:
    with pytest.raises(pl.PluginContractError, match=message):
        pl.check_plugin(obj)


# ------------------------------------------------------------------ registry: built-in


def test_builtin_accepts_instances_classes_factories_and_lists() -> None:
    r = pl.PluginRegistry()
    r.load_builtin([FakeBlend])
    r.load_builtin([lambda: [FakePrompt()]])
    assert [p.id for p in r.by_role(pl.Role.GENERATE)] == ["generate.fake-blend"]
    assert "prompt.fake-template" in r
    assert {e.source for e in r.entries()} == {pl.Source.BUILTIN}
    assert r.problems == []


def test_invalid_and_duplicate_plugins_become_problems() -> None:
    r = pl.PluginRegistry()
    r.load_builtin([FakeBlend, FakeBlend, lambda: broken(id="nope")])
    assert len(r) == 1
    assert [p.error.split(":")[0] for p in r.problems] == [
        "duplicate plugin id 'generate.fake-blend'",
        "bad plugin id 'nope'",
    ]


def test_a_failing_factory_becomes_a_problem() -> None:
    def explode() -> object:
        raise RuntimeError("no GPU")

    r = pl.PluginRegistry()
    r.load_builtin([explode])
    assert len(r) == 0
    assert "RuntimeError: no GPU" in r.problems[0].error


# ------------------------------------------------------------------ registry: entry points


@pytest.fixture
def importable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "site"
    folder.mkdir()
    monkeypatch.syspath_prepend(str(folder))
    return folder


FAKE_MODULE = """
from pydantic import BaseModel
from komadirector.plugins import Health, Result, Role

class S(BaseModel):
    pass

class Plugin:
    id = "{id}"
    version = "1"
    role = Role("{role}")
    capabilities = frozenset()
    settings_schema = S
    def health(self):
        return Health.ok()
    def run(self, job, settings, progress):
        return Result.success()
"""


def write_module(folder: Path, name: str, plugin_id: str, extra: str = "") -> Path:
    path = folder / f"{name}.py"
    body = FAKE_MODULE.format(id=plugin_id, role=plugin_id.split(".")[0]) + textwrap.dedent(extra)
    path.write_text(body, encoding="utf-8")
    return path


def test_entry_points(importable: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_module(importable, "ep_plugins_ok", "evaluate.fake-score", "\ndef make():\n    return [Plugin()]\n")
    eps = [
        importlib.metadata.EntryPoint("score", "ep_plugins_ok:make", reg.ENTRY_POINT_GROUP),
        importlib.metadata.EntryPoint("missing", "ep_plugins_missing:make", reg.ENTRY_POINT_GROUP),
    ]
    monkeypatch.setattr(
        importlib.metadata, "entry_points", lambda group: eps if group == reg.ENTRY_POINT_GROUP else []
    )
    r = pl.PluginRegistry()
    r.load_entry_points()
    assert [e.plugin.id for e in r.entries()] == ["evaluate.fake-score"]
    assert r.entries()[0].source is pl.Source.ENTRY_POINT
    assert r.problems[0].origin == "?:missing"
    assert "ModuleNotFoundError" in r.problems[0].error
    sys.modules.pop("ep_plugins_ok", None)


# ------------------------------------------------------------------ registry: folders


def test_folder_modules_and_packages(tmp_path: Path) -> None:
    folder = tmp_path / "plugins"
    folder.mkdir()
    write_module(folder, "single", "segment.fake-grid", "\nPLUGINS = [Plugin]\n")
    pkg = folder / "pack"
    pkg.mkdir()
    write_module(pkg, "impl", "render.fake-video")
    (pkg / "__init__.py").write_text(
        "from .impl import Plugin\n\ndef plugins():\n    return Plugin()\n", encoding="utf-8"
    )
    (folder / "nothing.py").write_text("x = 1\n", encoding="utf-8")
    (folder / "crash.py").write_text("raise ImportError('needs torch')\n", encoding="utf-8")
    (folder / "_private.py").write_text("raise SystemExit('must not be imported')\n", encoding="utf-8")
    (folder / "notes.txt").write_text("ignored", encoding="utf-8")

    r = pl.PluginRegistry()
    r.load_folder(folder)
    assert sorted(e.plugin.id for e in r.entries()) == ["render.fake-video", "segment.fake-grid"]
    problems = {Path(p.origin).name: p.error for p in r.problems}
    assert set(problems) == {"crash.py", "nothing.py"}
    assert "needs torch" in problems["crash.py"]
    assert "neither PLUGINS nor plugins()" in problems["nothing.py"]


def test_missing_folder_is_fine(tmp_path: Path) -> None:
    r = pl.PluginRegistry()
    r.load_folder(tmp_path / "absent")
    assert len(r) == 0 and r.problems == []


# ------------------------------------------------------------------ discover


def test_discover_uses_all_sources_in_priority_order(
    isolated_config_dir: Path, importable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_module(importable, "ep_plugins_dup", "generate.fake-blend", "\nPLUGINS = [Plugin]\n")
    eps = [importlib.metadata.EntryPoint("dup", "ep_plugins_dup:PLUGINS", reg.ENTRY_POINT_GROUP)]
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group: eps)
    user_folder = isolated_config_dir / "plugins"
    user_folder.mkdir()
    write_module(user_folder, "mine", "preprocess.fake-clean", "\nPLUGINS = [Plugin]\n")

    r = pl.discover([FakeBlend])
    sources = {e.plugin.id: e.source for e in r.entries()}
    assert sources == {"generate.fake-blend": pl.Source.BUILTIN, "preprocess.fake-clean": pl.Source.FOLDER}
    assert "duplicate" in r.problems[0].error  # the entry point lost to the built-in
    sys.modules.pop("ep_plugins_dup", None)


def test_discover_can_skip_sources() -> None:
    r = pl.discover([FakePrompt], entry_points=False, folders=[])
    assert [e.plugin.id for e in r.entries()] == ["prompt.fake-template"]


# ------------------------------------------------------------------ intent and key timing


def test_contract_version_is_2() -> None:
    assert pl.CONTRACT_VERSION == "2"


def test_intent_checklist_and_text() -> None:
    intent = pl.Intent(
        description="She turns",
        steps=(pl.IntentStep(at=0.5, text="face shows"),),
        camera="zoom in",
        keep=("scarf",),
        avoid=("bubble",),
    )
    assert [i.id for i in intent.checklist()] == ["step:0", "camera", "keep:0", "avoid:0"]
    assert intent.as_text().splitlines() == [
        "She turns",
        "At 0.5: face shows",
        "Camera: zoom in",
        "Keep: scarf",
        "Avoid: bubble",
    ]
    assert not intent.is_empty() and pl.Intent().is_empty() and pl.Intent().checklist() == []


def test_intent_rejects_unknown_fields_and_bad_steps() -> None:
    with pytest.raises(ValueError):
        pl.Intent.model_validate({"description": "x", "mood": "sad"})
    with pytest.raises(ValueError):
        pl.IntentStep(at=1.5, text="late")
    with pytest.raises(ValueError):
        pl.IntentStep(at=0.5, text="")


def test_key_timing_fraction() -> None:
    assert pl.KeyTiming(time_sec=1, prev_time_sec=0, next_time_sec=4).fraction == 0.25
    assert pl.KeyTiming(time_sec=9, prev_time_sec=0, next_time_sec=4).fraction == 1.0
    assert pl.KeyTiming(time_sec=1).fraction is None
    assert pl.KeyTiming(time_sec=1, prev_time_sec=2, next_time_sec=2).fraction is None


def test_old_inputs_still_validate_and_new_fields_default_to_nothing(tmp_path: Path) -> None:
    gen = pl.GenerateInput(cut_a=tmp_path / "a.png", cut_b=tmp_path / "b.png")
    assert gen.intent is None and gen.timing is None and gen.references == () and gen.sketch is None
    for model in (pl.PromptInput, pl.MotionInput, pl.EvaluateInput):
        assert model.model_fields["intent"].default is None


def test_wire_leaves_out_defaults_so_older_plugins_still_accept_the_job(tmp_path: Path) -> None:
    from komadirector.plugins import wire

    job = pl.Job(
        id="j",
        input=pl.GenerateInput(cut_a=tmp_path / "a.png", cut_b=tmp_path / "b.png"),
        output_dir=tmp_path,
    )
    assert set(wire.job_to_wire(job)["input"]) == {"cut_a", "cut_b"}
    with_intent = job.model_copy(
        update={"input": job.input.model_copy(update={"intent": pl.Intent(description="x")})}
    )
    back = wire.job_from_wire(wire.job_to_wire(with_intent))
    assert isinstance(back.input, pl.GenerateInput) and back.input.intent == pl.Intent(description="x")
