// Real Electron end-to-end tests for copy-only Save as crash recovery and local-drive policy
//: real Electron main + preload + compiled UI + real Python core.
import { call } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, describe, test } from "node:test";
import type { Page } from "playwright-core";
import { clickMenu, isAlive, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { corePid, type Launched, launch } from "./launch.ts";

const SITECUSTOMIZE = `
import os
import shutil
import time
from pathlib import Path

_mode = os.environ.get("KOMADIRECTOR_TEST_SAVE_AS_MODE")
_target = os.environ.get("KOMADIRECTOR_TEST_PAUSE_TARGET")
_marker = os.environ.get("KOMADIRECTOR_TEST_PAUSE_MARKER")


def _hold_forever(marker_path: Path, note: str) -> None:
    marker_path.write_text(note, encoding="utf-8")
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        time.sleep(0.05)


if _mode == "pause-after-publish" and _target and _marker:
    from komadirector.project import store as _store

    _real_open = _store.open_project
    _target_path = Path(_target).resolve()
    _marker_path = Path(_marker)

    def _pausing_open(folder: Path):
        if Path(folder).resolve() == _target_path and not _marker_path.exists():
            _hold_forever(_marker_path, "published")
        return _real_open(folder)

    _store.open_project = _pausing_open

elif _mode == "pause-mid-copy" and _marker:
    _real_copy2 = shutil.copy2
    _marker_path = Path(_marker)
    _copied = 0

    def _pausing_copy2(src, dst, *, follow_symlinks=True):
        global _copied
        res = _real_copy2(src, dst, follow_symlinks=follow_symlinks)
        _copied += 1
        if _copied == 1 and not _marker_path.exists():
            _hold_forever(_marker_path, "mid-copy")
        return res

    shutil.copy2 = _pausing_copy2

elif _mode == "pause-before-publish" and _marker:
    from komadirector.project import untitled as _untitled

    _real_rename = Path.rename
    _marker_path = Path(_marker)

    def _pausing_rename(self: Path, dst):
        if _untitled.STAGING_PREFIX_TAG in self.name and not _marker_path.exists():
            _hold_forever(_marker_path, "before-publish")
        return _real_rename(self, dst)

    Path.rename = _pausing_rename
`.trimStart();

/** Read the current core endpoint from the renderer's shell bridge. */
async function getEndpoint(page: Page): Promise<CoreEndpoint> {
  const endpoint = await page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ ok: boolean; value: { endpoint: CoreEndpoint | null } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });
  assert.ok(endpoint, "core endpoint should be available while ready");
  return endpoint;
}

describe("Save as copy-only recovery and local-drive policy", () => {
  const shells: Launched[] = [];
  const pids: number[] = [];
  const dirs: string[] = [];

  afterEach(async () => {
    while (shells.length > 0) {
      const s = shells.pop()!;
      await s.close({ allowForcedExit: true }).catch(() => undefined);
    }
    while (pids.length > 0) {
      const pid = pids.pop()!;
      await until(async () => !isAlive(pid), (dead) => dead, `core pid ${pid} to exit`, 10_000).catch(
        () => undefined,
      );
    }
    while (dirs.length > 0) {
      const dir = dirs.pop()!;
      await rm(dir, { recursive: true, force: true, maxRetries: 5 }).catch(() => undefined);
    }
  });

  async function launchTracked(env: Record<string, string>): Promise<{ shell: Launched; pid: number }> {
    const shell = await launch(env);
    shells.push(shell);
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    const pid = await corePid(shell.app);
    assert.ok(pid, "core pid should be known");
    pids.push(pid);
    return { shell, pid };
  }

  async function makeWork(prefix: string): Promise<{ work: string; configDir: string; pythonPath: string }> {
    const work = await realpath(await mkdtemp(path.join(tmpdir(), prefix)));
    dirs.push(work);
    const configDir = path.join(work, "config");
    const hookDir = path.join(work, "pyhook");
    await mkdir(configDir, { recursive: true });
    await mkdir(hookDir, { recursive: true });
    await writeFile(path.join(hookDir, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    const existingPythonPath = process.env.PYTHONPATH;
    const pythonPath = existingPythonPath ? `${hookDir}${path.delimiter}${existingPythonPath}` : hookDir;
    return { work, configDir, pythonPath };
  }

  test("killing the core after Save as publish and before commit recovers target and marks original Untitled saved", async () => {
    const { work, configDir, pythonPath } = await makeWork("komadirector-save-as-publish-");
    const target = path.join(work, "saved-after-crash");
    const marker = path.join(work, "published.marker");

    const { shell, pid: firstPid } = await launchTracked({
      KOMADIRECTOR_CONFIG_DIR: configDir,
      PYTHONPATH: pythonPath,
      KOMADIRECTOR_TEST_SAVE_AS_MODE: "pause-after-publish",
      KOMADIRECTOR_TEST_PAUSE_TARGET: target,
      KOMADIRECTOR_TEST_PAUSE_MARKER: marker,
    });
    const { app, page } = shell;
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();

    // Seed an unrelated Recent project so a fallback bug would open it instead of the Save as target.
    const olderDir = path.join(work, "older-recent");
    const client1 = followingClient(await getEndpoint(page));
    await call(client1.api.POST("/project/create", { body: { folder: olderDir } }));
    await page.getByTestId("project-name").filter({ hasText: /^older-recent$/ }).waitFor();
    await call(client1.api.POST("/project/untitled", { body: {} }));
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();

    await clickMenu(app, "workspace.arrange");
    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "panel"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();

    const beforeView = await call(client1.api.GET("/project"));
    assert.equal(beforeView.untitled, true);
    const untitledSource = beforeView.folder;

    await stubSaveDialog(app, target);
    await page.getByRole("button", { name: "Save as…" }).click();

    await until(async () => existsSync(marker), (seen) => seen, "core to pause right after Save as publish");
    assert.equal(existsSync(path.join(target, "project.json")), true, "publish already moved staged copy to target");
    assert.equal(existsSync(path.join(untitledSource, "project.json")), true, "copy-only Save as keeps source intact");

    process.kill(firstPid, "SIGKILL");

    const secondPid = await until(
      () => corePid(app),
      (pid): pid is number => pid !== null && pid !== firstPid,
      "replacement core after crash",
      30_000,
    );
    assert.ok(secondPid !== null);
    pids.push(secondPid);
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });

    await page.getByTestId("project-name").filter({ hasText: /^saved-after-crash$/ }).waitFor({ timeout: 15_000 });
    await clickMenu(app, "workspace.arrange");
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });

    const client2 = followingClient(await getEndpoint(page));
    const recovered = await call(client2.api.GET("/project"));
    assert.equal(path.resolve(recovered.folder), path.resolve(target));
    assert.equal(recovered.untitled, false);
    assert.equal(recovered.project.cuts.length, 2);

    assert.equal(existsSync(path.join(untitledSource, "project.json")), true, "original Untitled must stay on disk");
    assert.equal(
      existsSync(path.join(untitledSource, ".komadirector-saved.json")),
      true,
      "original Untitled must be marked saved so next cold launch skips it",
    );
    assert.equal(existsSync(path.join(configDir, "save-as.json")), false, "Save as journal must be cleared");

    const settings = await call(client2.api.GET("/settings"));
    assert.equal(
      path.resolve(settings.recentProjects[0]?.folder ?? ""),
      path.resolve(target),
      "recovered Save as target must be first in Recent",
    );

    // Cold relaunch opens saved-after-crash, not the saved original Untitled.
    await shell.close();
    shells.pop();
    const { shell: cold } = await launchTracked({ KOMADIRECTOR_CONFIG_DIR: configDir });
    await cold.page.getByTestId("project-name").filter({ hasText: /^saved-after-crash$/ }).waitFor({ timeout: 15_000 });
    assert.equal(existsSync(path.join(untitledSource, "project.json")), true, "original Untitled stays untouched");
  });

  for (const mode of ["pause-mid-copy", "pause-before-publish"] as const) {
    test(`killing the core during ${mode} keeps original Untitled intact and allows retrying Save as`, async () => {
      const { work, configDir, pythonPath } = await makeWork(`komadirector-save-as-${mode}-`);
      const target = path.join(work, `retry-${mode}`);
      const marker = path.join(work, `${mode}.marker`);

      const { shell, pid: firstPid } = await launchTracked({
        KOMADIRECTOR_CONFIG_DIR: configDir,
        PYTHONPATH: pythonPath,
        KOMADIRECTOR_TEST_SAVE_AS_MODE: mode,
        KOMADIRECTOR_TEST_PAUSE_MARKER: marker,
      });
      const { app, page } = shell;
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();

      await clickMenu(app, "workspace.arrange");
      await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "cut"));
      await page.getByTestId("import-files").click();
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();

      const client1 = followingClient(await getEndpoint(page));
      const untitledSource = (await call(client1.api.GET("/project"))).folder;

      await stubSaveDialog(app, target);
      await page.getByRole("button", { name: "Save as…" }).click();
      await until(async () => existsSync(marker), (seen) => seen, `core to pause at ${mode}`);
      assert.equal(existsSync(target), false, "target must not exist before publish completes");
      assert.equal(existsSync(path.join(untitledSource, "project.json")), true, "original Untitled must stay intact");

      process.kill(firstPid, "SIGKILL");

      // Wait for restart, then close and relaunch cleanly without the pause hook to retry Save as.
      const secondPid = await until(
        () => corePid(app),
        (pid): pid is number => pid !== null && pid !== firstPid,
        "replacement core after crash",
        30_000,
      );
      assert.ok(secondPid !== null);
      pids.push(secondPid);
      await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
      await clickMenu(app, "workspace.arrange");
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });

      const client2 = followingClient(await getEndpoint(page));
      const reopened = await call(client2.api.GET("/project"));
      assert.equal(path.resolve(reopened.folder), path.resolve(untitledSource));
      assert.equal(reopened.untitled, true);
      assert.equal(existsSync(path.join(configDir, "save-as.json")), false, "journal must be cleared");
      // Staging folder is preserved on disk (never auto-deleted by recovery).
      const entries = await readdir(work);
      assert.ok(entries.some((name) => name.includes(".komadirector-saving-")), "staging folder preserved on disk");

      // Retrying Save as right in the recovered session (marker already exists so hook won't pause)
      // to the exact same target succeeds cleanly.
      await stubSaveDialog(app, target);
      await page.getByRole("button", { name: "Save as…" }).click();
      await page
        .getByTestId("project-name")
        .filter({ hasText: new RegExp(`^retry-${mode}$`) })
        .waitFor({ timeout: 15_000 });

      const client3 = followingClient(await getEndpoint(page));
      const saved = await call(client3.api.GET("/project"));
      assert.equal(path.resolve(saved.folder), path.resolve(target));
      assert.equal(saved.untitled, false);
      assert.equal(saved.project.cuts.length, 2);
      assert.equal(existsSync(path.join(untitledSource, ".komadirector-saved.json")), true);
    });
  }

  test("normal Save as keeps original Untitled marked saved and rejects UNC paths", async () => {
    const { work, configDir } = await makeWork("komadirector-save-as-normal-");
    const target = path.join(work, "saved-local");

    const { shell } = await launchTracked({ KOMADIRECTOR_CONFIG_DIR: configDir });
    const { app, page } = shell;
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();

    await clickMenu(app, "workspace.arrange");
    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "cut"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();

    const client = followingClient(await getEndpoint(page));
    const untitledSource = (await call(client.api.GET("/project"))).folder;

    // 1) UNC path chosen through the UI Save as dialog is rejected with a visible on-screen error
    //    ("not yet supported") and leaves Untitled open and intact.
    await stubSaveDialog(app, "\\\\fileserver\\share\\ep01");
    await page.getByRole("button", { name: "Save as…" }).click();
    await page
      .getByRole("alert")
      .filter({ hasText: /not yet supported/i })
      .waitFor({ timeout: 10_000 });
    assert.equal(existsSync(path.join(untitledSource, ".komadirector-saved.json")), false);
    assert.equal(path.resolve((await call(client.api.GET("/project"))).folder), path.resolve(untitledSource));

    // 2) Local drive Save as succeeds, keeps original Untitled marked saved, and relaunch opens target.
    await stubSaveDialog(app, target);
    await page.getByRole("button", { name: "Save as…" }).click();
    await page.getByTestId("project-name").filter({ hasText: /^saved-local$/ }).waitFor({ timeout: 15_000 });
    assert.equal(existsSync(path.join(untitledSource, "project.json")), true, "original Untitled stays on disk");
    assert.equal(existsSync(path.join(untitledSource, ".komadirector-saved.json")), true, "original Untitled marked saved");

    await shell.close();
    shells.pop();
    const { shell: relaunched } = await launchTracked({ KOMADIRECTOR_CONFIG_DIR: configDir });
    await relaunched.page.getByTestId("project-name").filter({ hasText: /^saved-local$/ }).waitFor({ timeout: 15_000 });
    assert.equal(existsSync(path.join(untitledSource, "project.json")), true, "original Untitled stays untouched on relaunch");
  });
});
