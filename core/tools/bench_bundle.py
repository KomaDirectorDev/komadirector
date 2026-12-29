"""Start a bundled core in a clean environment and measure its size and start-up time.

The bundle is copied to a new temporary folder (so it must be relocatable) and started with an
environment that holds only what Windows itself needs: PATH is the Windows system folders, and no
PYTHON* variable or virtual environment is passed on. The tool checks first that no `python`,
`python3` or `py` can be found on that PATH. Each start is timed from process creation to the
`ready` line; the first start after copying is cold for the file cache and is reported apart.

After the starts it talks to the last core: `/health`, `/plugins`, creates a project, imports a
generated image and fetches its thumbnail (Pillow inside the bundle). With `--install PIP_ARGS...`
the copied bundle first installs those packages into a plugin environment of the fresh config
folder (`komadirector plugins install bench -- ...`, needs network for pip), and `--run-job
PLUGIN_ID...` runs a preprocess job through each plugin: one from that environment checks a plugin
installed outside the bundle, a bundled one (`preprocess.bubbles-heuristic`, numpy and OpenCV)
checks the bundle's own native dependencies.

The bundle layout is detected: `komadirector-core.exe` (a PyInstaller trial) or `python.exe` /
`bin/python3` (the embedded runtime that `core/packaging/build-bundle.ps1` builds).

With `--expect PLUGIN_ID...` the bundle must list those plugins (the default set that
`core/packaging/build-bundle.ps1` bundles). The plugins installed with `--install` must be
listed as process plugins (they run from their environment, not from the bundle).

Exits non-zero when the core is unhealthy, a plugin fails to load or an expected one is missing,
the thumbnail is missing or a job does not succeed, so CI can run it (`.github/workflows/ci.yml`).

Usage (from core/, with the development venv's Python, which only drives the test):
  .venv/Scripts/python tools/bench_bundle.py ../build/bundle/komadirector-core --runs 5
  .venv/Scripts/python tools/bench_bundle.py <bundle> --install ../plugins/fake \
      --run-job preprocess.fake-tone preprocess.bubbles-heuristic
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

TOKEN = "bench-bundle-token"
OPENING = "X-Project-Opening"
"""The header a change names its project opening in (strict W, docs/design/project-opening.md)."""


def folder_size(folder: Path) -> tuple[int, int]:
    files = [p for p in folder.rglob("*") if p.is_file()]
    return sum(p.stat().st_size for p in files), len(files)


def core_command(bundle: Path) -> list[str]:
    exe = bundle / "komadirector-core.exe"
    if exe.exists():
        return [str(exe)]
    for python in (bundle / "python.exe", bundle / "bin" / "python3"):
        if python.exists():
            return [str(python), "-I", "-m", "komadirector"]
    raise SystemExit(f"no core executable in {bundle}")


def clean_environment(config: Path) -> dict[str, str]:
    """Only what the OS needs; PATH without any Python."""
    if sys.platform == "win32":
        root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        keep = ("SystemRoot", "SystemDrive", "windir", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        # Only System32: the Windows folder itself may hold the py launcher (py.exe).
        env["PATH"] = os.path.join(root, "System32")
    else:
        keep = ("HOME", "TMPDIR", "LANG")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    env["KOMADIRECTOR_CONFIG_DIR"] = str(config)
    env["KOMADIRECTOR_TOKEN"] = TOKEN
    return env


def pythons_on_path(env: dict[str, str]) -> list[str]:
    found = []
    for name in ("python", "python3", "py"):
        hit = shutil.which(name, path=env["PATH"])
        if hit:
            found.append(hit)
    return found


def start(command: list[str], env: dict[str, str], cwd: Path) -> tuple[subprocess.Popen[str], int, float]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [*command, "serve", "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=cwd,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    elapsed = time.perf_counter() - t0
    if not line:
        proc.kill()
        _, err = proc.communicate()
        raise SystemExit(f"the core exited before it was ready:\n{err}")
    return proc, json.loads(line)["port"], elapsed


def stop(proc: subprocess.Popen[str]) -> None:
    proc.kill()
    proc.communicate(timeout=30)


def exercise(port: int, work: Path, run_jobs: list[str]) -> dict[str, Any]:
    auth = {"Authorization": f"Bearer {TOKEN}"}
    out: dict[str, Any] = {}
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=auth, timeout=120) as c:
        out["health"] = c.get("/health").raise_for_status().json()
        plugins = c.get("/plugins").raise_for_status().json()
        out["plugins"] = sorted(f"{p['id']} ({p['runner']})" for p in plugins["plugins"])
        out["pluginProblems"] = plugins.get("problems", [])
        image = work / "cut.png"
        Image.new("RGB", (640, 480), (200, 120, 40)).save(image)
        # Strict W: every change names the project opening it was made for (`none` before one is open).
        c.headers[OPENING] = "none"
        created = c.post("/project/create", json={"folder": str(work / "project")}).raise_for_status()
        c.headers[OPENING] = created.json()["opening"]
        cut = c.post("/cuts/import", json={"files": [str(image)]}).raise_for_status().json()["cuts"][0]
        thumb = c.get(f"/img/cut/{cut['id']}", params={"w": 128, "token": TOKEN})
        out["thumbnail"] = f"{thumb.status_code} {thumb.headers.get('content-type')} {len(thumb.content)} B"
        out["jobs"] = []
        for plugin_id in run_jobs:
            job = (
                c.post("/jobs", json={"pluginId": plugin_id, "input": {"image": cut["src"]}})
                .raise_for_status()
                .json()
            )
            t0 = time.monotonic()
            while job["state"] in ("queued", "running") and time.monotonic() - t0 < 600:
                time.sleep(0.2)
                job = c.get(f"/jobs/{job['id']}").raise_for_status().json()
            result = {k: job.get(k) for k in ("pluginId", "state", "outputs", "error")}
            result["sec"] = round(time.monotonic() - t0, 1)
            result["health"] = c.get(f"/plugins/{plugin_id}/health").raise_for_status().json()
            out["jobs"].append(result)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("bundle", type=Path, help="the bundle folder")
    ap.add_argument("--runs", type=int, default=5, help="timed starts after the first (cold) one")
    ap.add_argument("--install", nargs="+", metavar="PIP_ARG", help="install into a plugin environment")
    ap.add_argument(
        "--run-job", nargs="+", default=[], metavar="PLUGIN_ID", help="run a preprocess job through each"
    )
    ap.add_argument("--expect", nargs="+", default=[], metavar="PLUGIN_ID", help="plugins it must list")
    ap.add_argument("--keep", action="store_true", help="keep the temporary folder")
    args = ap.parse_args()

    size, files = folder_size(args.bundle)
    tmp = Path(tempfile.mkdtemp(prefix="komadirector-bundle-"))
    try:
        bundle = tmp / "bundle"
        t0 = time.perf_counter()
        shutil.copytree(args.bundle, bundle)
        copy_sec = time.perf_counter() - t0
        config = tmp / "config"
        config.mkdir()
        env = clean_environment(config)
        found = pythons_on_path(env)
        if found:
            raise SystemExit(f"a Python is on the clean PATH: {found}")
        command = core_command(bundle)
        install: dict[str, Any] = {}
        if args.install:
            pip_args = [str(Path(a).resolve()) if Path(a).exists() else a for a in args.install]
            t0 = time.perf_counter()
            done = subprocess.run(
                [*command, "plugins", "install", "bench", "--", *pip_args],
                env=env,
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode != 0:
                raise SystemExit(f"plugins install failed:\n{done.stdout}\n{done.stderr}")
            env_size, env_files = folder_size(config / "plugin-envs" / "bench")
            install = {
                "pluginEnv": {
                    "installSec": round(time.perf_counter() - t0, 1),
                    "sizeMiB": round(env_size / 2**20, 1),
                    "files": env_files,
                    "registered": done.stdout.strip().splitlines(),
                }
            }

        proc, _, first = start(command, env, tmp)
        stop(proc)
        times = []
        for i in range(args.runs):
            proc, port, sec = start(command, env, tmp)
            times.append(sec)
            if i < args.runs - 1:
                stop(proc)
        try:
            work = tmp / "work"
            work.mkdir()
            checks = exercise(port, work, args.run_job)
        finally:
            stop(proc)

        report = {
            "bundle": str(args.bundle),
            "command": [Path(command[0]).name, *command[1:]],
            "sizeMiB": round(size / 2**20, 1),
            "files": files,
            "copySec": round(copy_sec, 2),
            "pythonOnCleanPath": found,
            "firstStartSec": round(first, 3),
            "startSec": {
                "runs": len(times),
                "median": round(statistics.median(times), 3) if times else None,
                "max": round(max(times), 3) if times else None,
            },
            **install,
            **checks,
        }
        print(json.dumps(report, indent=2))
        failures = []
        if checks["health"].get("status") != "ok":
            failures.append("health is not ok")
        if checks["pluginProblems"]:
            failures.append("plugins failed to load")
        listed = {p.split(" ", 1)[0] for p in checks["plugins"]}
        missing = [p for p in args.expect if p not in listed]
        if missing:
            failures.append(f"plugins missing: {', '.join(missing)}")
        if not checks["thumbnail"].startswith("200 "):
            failures.append("no thumbnail")
        for job in checks["jobs"]:
            if job["state"] != "succeeded":
                failures.append(f"job {job['pluginId']} {job['state']}")
        if args.install:
            runners = dict(p.split(" ", 1) for p in checks["plugins"])
            lines = install["pluginEnv"]["registered"]
            registered = [line.split()[1] for line in lines if line.startswith("registered ")]
            from_env = [p for p in registered if runners.get(p) == "(process)"]
            if not from_env:
                failures.append("no plugin from the plugin environment is listed as a process plugin")
        if failures:
            raise SystemExit("bundle check failed: " + ", ".join(failures))
    finally:
        if args.keep:
            print(f"kept {tmp}", file=sys.stderr)
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
