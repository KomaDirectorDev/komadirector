// Real Electron end-to-end test of Save as mid-file progress and reconnect/reload state:
// real main + preload + compiled UI + real Python core.
// Holds a multi-chunk file copy mid-file via sitecustomize (no real-time sleeps), verifies that
// byte-percentage progress is shown mid-file, reloads the renderer window mid-copy so the WebSocket
// reconnects fresh, verifies that the screen restores the active Save as state from `hello`, and
// verifies that releasing the copy clears the busy state cleanly once Save as completes.
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import type { Page } from "playwright-core";
import { followingClient } from "../../test/current-opening.ts";
import { clickMenu, isAlive, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { corePid, launch } from "./launch.ts";

/** Holds Save as on the first mid-file chunk progress update until the release file exists. */
const SITECUSTOMIZE = `
import os
import time
from pathlib import Path

_marker = os.environ.get("KOMADIRECTOR_TEST_MIDFILE_PAUSED")
_release = os.environ.get("KOMADIRECTOR_TEST_MIDFILE_RELEASE")

if _marker and _release:
    from komadirector.project import untitled as _untitled

    _real = _untitled._copy_project_tree

    def _paused_copy_tree(source, target, *, on_progress=None, should_stop=None, **_kw):
        def _wrapped(progress):
            if on_progress is not None:
                on_progress(progress)
            if 0 < progress.copied_bytes < progress.total_bytes and not Path(_marker).exists():
                Path(_marker).write_text(f"{progress.copied_bytes}/{progress.total_bytes}", encoding="utf-8")
                deadline = time.monotonic() + 60.0
                while not Path(_release).exists() and time.monotonic() < deadline:
                    time.sleep(0.05)

        return _real(
            source,
            target,
            on_progress=_wrapped,
            should_stop=should_stop,
            chunk_size=64 * 1024,
            progress_interval=0.0,
            chunked_min_bytes=0,
        )

    _untitled._copy_project_tree = _paused_copy_tree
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

describe("Save as mid-file progress and reload/reconnect state", () => {
  const cleanups: (() => Promise<void>)[] = [];
  after(async () => {
    for (const cleanup of cleanups.reverse()) await cleanup().catch(() => undefined);
  });

  test("shows mid-file progress, restores busy state after reload/reconnect, and clears on completion", async () => {
    const work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-save-progress-")));
    const hookDir = path.join(work, "hook");
    const config = path.join(work, "config");
    await mkdir(hookDir);
    await mkdir(config);
    await writeFile(path.join(hookDir, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    const marker = path.join(work, "midfile.paused");
    const release = path.join(work, "midfile.release");

    const existing = process.env.PYTHONPATH;
    const shell = await launch({
      KOMADIRECTOR_CONFIG_DIR: config,
      PYTHONPATH: existing ? `${hookDir}${path.delimiter}${existing}` : hookDir,
      KOMADIRECTOR_TEST_MIDFILE_PAUSED: marker,
      KOMADIRECTOR_TEST_MIDFILE_RELEASE: release,
    });
    let pid: number | null = null;
    cleanups.push(async () => {
      if (pid !== null) await until(async () => !isAlive(pid!), (dead) => dead, `core pid ${pid} to exit`, 15_000);
    });
    cleanups.push(async () => {
      await writeFile(release, "cleanup", "utf-8").catch(() => undefined);
      await shell.close({ allowForcedExit: true }).catch(() => undefined);
      await rm(work, { recursive: true, force: true, maxRetries: 5 });
    });

    const { app, page } = shell;
    page.on("dialog", () => undefined);
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    pid = await corePid(app);
    assert.ok(pid, "core pid should be known");

    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    await clickMenu(app, "workspace.arrange");
    const { api } = followingClient(await getEndpoint(page));
    await call(api.POST("/cuts/import", { body: { files: await writeImages(path.join(work, "images"), 2, "cut") } }));
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });

    const source = (await call(api.GET("/project"))).folder;
    await writeFile(path.join(source, "large.bin"), Buffer.alloc(256 * 1024, 0x5a));
    const target = path.join(work, "saved-large");
    await stubSaveDialog(app, target);

    try {
      await page.getByTestId("save-as").click();
      await until(async () => existsSync(marker), (seen) => seen, "Save as to pause mid-file", 15_000);

      // (b) Progress banner shows mid-file byte percentage while copying a large file.
      const banner = page.getByTestId("save-as-progress");
      await banner.filter({ hasText: /Saving… \d+ \/ \d+ \(\d+%\)/ }).waitFor({ timeout: 10_000 });
      assert.equal(await page.getByTestId("save-as").isDisabled(), true);

      // (a) Reloading the renderer drops and reconnects the WebSocket: hello restores active Save as state.
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 20_000 });
      await banner.filter({ hasText: /Saving… \d+ \/ \d+ \(\d+%\)/ }).waitFor({ timeout: 10_000 });
      assert.equal(await page.getByTestId("save-as").isDisabled(), true);

      // Release the copy and verify the busy state clears cleanly when Save as completes.
      await writeFile(release, "go", "utf-8");
      await page.getByTestId("project-name").filter({ hasText: /^saved-large$/ }).waitFor({ timeout: 15_000 });
      await banner.waitFor({ state: "detached", timeout: 10_000 });
      assert.equal(existsSync(path.join(target, "large.bin")), true);
    } finally {
      await writeFile(release, "finally", "utf-8").catch(() => undefined);
    }
  });
});
