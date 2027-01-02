// CoreProcess against a real core: crash restarts and the restart limit. Plain Node, no Electron.
import { call } from "@komadirector/core-client";
import { followingClient } from "../../../test/current-opening.ts";
import type { CoreStatus } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { PNG } from "pngjs";
import { CoreProcess, bundledCore, chooseCore, developmentCore, shutdownRefusalMessage, terminate } from "../../src/core.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../../core");

async function until(check: () => boolean | Promise<boolean>, what: string, ms = 30_000): Promise<void> {
  const deadline = Date.now() + ms;
  while (!(await check())) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

test("a crashing core is restarted until it crashes too often", async () => {
  const config = await mkdtemp(path.join(tmpdir(), "komadirector-core-"));
  const core = new CoreProcess({ ...developmentCore(coreDir), env: { KOMADIRECTOR_CONFIG_DIR: config }, maxRestarts: 1 });
  const seen: CoreStatus[] = [];
  core.onStatus((s) => seen.push(s));
  try {
    assert.equal((await core.start()).state, "ready");
    const first = core.pid!;
    process.kill(first, "SIGKILL");
    await until(() => core.status.state === "ready" && core.pid !== first, "the automatic restart");

    process.kill(core.pid!, "SIGKILL");
    await until(() => core.status.state === "failed" && /not restarting/.test(core.status.message ?? ""), "giving up");
    await new Promise((r) => setTimeout(r, 1000));
    assert.equal(core.status.state, "failed", "no restart after the limit");
    assert.equal(core.pid, null);

    // An explicit restart resets the limit.
    assert.equal((await core.restart()).state, "ready");
    assert.deepEqual(
      seen.map((s) => s.state),
      ["starting", "ready", "failed", "starting", "ready", "failed", "failed", "stopped", "starting", "ready"],
    );
  } finally {
    await core.stop();
    await rm(config, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("stop() while the core is starting settles start() at once", async () => {
  const config = await mkdtemp(path.join(tmpdir(), "komadirector-core-"));
  const core = new CoreProcess({ ...developmentCore(coreDir), env: { KOMADIRECTOR_CONFIG_DIR: config } });
  try {
    const starting = core.start();
    assert.equal(core.status.state, "starting");
    const began = Date.now();
    await core.stop("quit while starting");
    const status = await starting;
    assert.equal(status.state, "stopped");
    assert.ok(Date.now() - began < 10_000, `start() settled after ${Date.now() - began} ms`);
    assert.equal(core.status.state, "stopped");
    assert.equal(core.pid, null);
  } finally {
    await core.stop();
    await rm(config, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("update shutdown refuses a running or queued job and waits for a clean exit", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-update-"));
  const core = new CoreProcess({
    ...developmentCore(coreDir),
    updateShutdown: true,
    env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config") },
  });
  try {
    const { endpoint } = await core.start();
    assert.ok(endpoint);
    const { api } = followingClient(endpoint);
    await call(api.POST("/project/create", { body: { folder: path.join(dir, "project") } }));
    const file = path.join(dir, "input.png");
    await writeFile(file, PNG.sync.write(new PNG({ width: 2, height: 2 })));
    const imported = await call(api.POST("/cuts/import", { body: { files: [file] } }));
    const cut = imported.cuts[0];
    assert.ok(cut);
    const job = await call(api.POST("/jobs", { body: {
      pluginId: "generate.fake-blend",
      input: { cut_a: cut.src, cut_b: cut.src, count: 1 },
      settings: { step_delay_sec: 5 },
    } }));
    await until(async () => {
      const status = await call(api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } }));
      return status.state === "running";
    }, "the running job");
    await assert.rejects(core.stopForUpdate(), /Finish or cancel queued and running jobs/);
    assert.equal(core.status.state, "ready");

    await call(api.POST("/jobs/pause"));
    const held = await call(api.POST("/jobs", { body: {
      pluginId: "generate.fake-blend",
      input: { cut_a: cut.src, cut_b: cut.src, count: 1 },
    } }));
    assert.equal(held.state, "queued");
    await call(api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: job.id } } }));
    await until(async () => {
      const status = await call(api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } }));
      return status.state === "cancelled";
    }, "the cancelled job");
    await assert.rejects(core.stopForUpdate(), /Finish or cancel queued and running jobs/);
    await call(api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: held.id } } }));
    await core.stopForUpdate();
    assert.equal(core.pid, null);
    assert.equal(core.status.state, "stopped");
  } finally {
    await core.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("a crash restart reopens the open project, or none, whatever project.reopenLast says (scenario review B5)", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-reopen-"));
  const core = new CoreProcess({ ...developmentCore(coreDir), untitled: true, env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config") } });
  const api = () => followingClient(core.status.endpoint!).api;
  const crash = async (): Promise<void> => {
    const pid = core.pid!;
    process.kill(pid, "SIGKILL");
    await until(() => core.status.state === "ready" && core.pid !== pid, "the automatic restart");
  };
  try {
    assert.equal((await core.start()).state, "ready");
    const working = path.join(dir, "working");
    await call(api().POST("/project/create", { body: { folder: working } }));
    await call(api().PUT("/settings/values/{key}", { params: { path: { key: "project.reopenLast" } }, body: false as never }));
    const open = (await call(api().GET("/project"))).folder;
    await until(() => core.openProject === open, "the core to announce the project");

    await crash();
    const view = await call(api().GET("/project"));
    assert.equal(view.folder, open, "the project the user was working in, not a new untitled one");
    assert.equal(view.untitled, false);

    // Closed before the crash: the restarted core opens nothing either.
    await call(api().POST("/project/close"));
    await until(() => core.openProject === null, "the core to announce no project");
    await crash();
    const { response } = await api().GET("/project");
    assert.equal(response.status, 409, "no project is open");
  } finally {
    await core.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});


test("terminate() kills a process that ignores the request to exit", async () => {
  const fixture = path.join(import.meta.dirname, "../fixtures", "ignore-sigterm.ts");
  const child = spawn(process.execPath, [fixture], { stdio: ["ignore", "pipe", "inherit"], windowsHide: true });
  await once(child.stdout!, "data"); // its SIGTERM handler is installed
  const began = Date.now();
  assert.equal(await terminate(child, 300), true);
  assert.ok(Date.now() - began < 5_000, `took ${Date.now() - began} ms`);
  assert.ok(child.exitCode !== null || child.signalCode !== null);
});

test("a bundled core runs isolated from the bundle's own interpreter", () => {
  const win = bundledCore("C:\\app\\resources\\core", "win32");
  assert.equal(win.python, path.join("C:\\app\\resources\\core", "python.exe"));
  assert.deepEqual(win.pythonArgs, ["-I"]);
  assert.equal(win.cwd, "C:\\app\\resources\\core");
  assert.equal(bundledCore("/Applications/KomaDirector.app/Contents/Resources/core", "darwin").python,
    path.join("/Applications/KomaDirector.app/Contents/Resources/core", "bin", "python3"));
  // A packaged app's bundle wins; otherwise the development checkout (unless KOMADIRECTOR_CORE_BUNDLE).
  assert.equal(chooseCore(coreDir, "/res/core").cwd, "/res/core");
  if (!process.env.KOMADIRECTOR_CORE_BUNDLE) assert.deepEqual(chooseCore(coreDir, null), developmentCore(coreDir));
});

// Runs only with a built bundle: KOMADIRECTOR_TEST_BUNDLE=<build>/komadirector-core (core/packaging/build-bundle.ps1).
test("the bundled core starts and answers", { skip: !process.env.KOMADIRECTOR_TEST_BUNDLE }, async () => {
  const config = await mkdtemp(path.join(tmpdir(), "komadirector-core-"));
  const bundle = path.resolve(process.env.KOMADIRECTOR_TEST_BUNDLE!);
  const core = new CoreProcess({ ...bundledCore(bundle), env: { KOMADIRECTOR_CONFIG_DIR: config } });
  try {
    const status = await core.start();
    assert.equal(status.state, "ready", status.message ?? "");
    const { baseUrl, token } = status.endpoint!;
    const health = (await (await fetch(`${baseUrl}/health`, { headers: { Authorization: `Bearer ${token}` } })).json()) as {
      status: string;
    };
    assert.equal(health.status, "ok");
  } finally {
    await core.stop();
    await rm(config, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("stop() kills a core that does not finish its graceful shutdown in time", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-stuck-stop-"));
  // The core takes the `shutdown` line and then hangs, like one stuck in a plugin call.
  await writeFile(
    path.join(dir, "sitecustomize.py"),
    "import time\nfrom komadirector.api import state as _state\n_state.CoreState.begin_shutdown = lambda self: time.sleep(600)\n",
  );
  const existing = process.env.PYTHONPATH;
  const core = new CoreProcess({
    ...developmentCore(coreDir),
    gracefulStopMs: 1_000,
    env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config"), PYTHONPATH: existing ? `${dir}${path.delimiter}${existing}` : dir },
  });
  try {
    assert.equal((await core.start()).state, "ready");
    const pid = core.pid!;
    const began = Date.now();
    assert.equal(await core.stop(), "killed");
    const ms = Date.now() - began;
    assert.ok(ms >= 900 && ms < 8_000, `stop() took ${ms} ms`);
    await until(() => { try { process.kill(pid, 0); return false; } catch { return true; } }, "the killed core to be gone");
    assert.equal(core.status.state, "stopped");
  } finally {
    await core.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("stop() lets a ready core shut down by itself", async () => {
  const config = await mkdtemp(path.join(tmpdir(), "komadirector-core-"));
  const core = new CoreProcess({ ...developmentCore(coreDir), env: { KOMADIRECTOR_CONFIG_DIR: config } });
  try {
    assert.equal((await core.start()).state, "ready");
    assert.equal(await core.stop(), "graceful");
    assert.equal(await core.stop(), "none");
  } finally {
    await core.stop();
    await rm(config, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("the shell follows the core's opening and a quit names it: a stale quit is refused and the core keeps running", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-quit-opening-"));
  const core = new CoreProcess({ ...developmentCore(coreDir), untitled: true, env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config") } });
  const announced: (string | undefined)[] = [];
  core.onProject(({ opening }) => announced.push(opening));
  try {
    assert.equal(core.opening, undefined, "unknown before a core announced one");
    const { endpoint } = await core.start();
    assert.ok(endpoint);
    const api = followingClient(endpoint).api;
    await until(() => core.opening !== undefined, "the startup announcement");
    const first = core.opening!;
    assert.equal((await call(api.GET("/project"))).opening, first, "the shell's opening is the core's");

    await call(api.POST("/project/create", { body: { folder: path.join(dir, "b") } }));
    await until(() => core.opening !== first, "the Create announcement");
    const second = core.opening!;
    assert.equal(core.startOpening, first, "the opening it started with stays");
    assert.equal((await call(api.GET("/project"))).opening, second);
    assert.deepEqual(announced, [first, second]);

    // A quit confirmed for the first opening is refused: nothing stops, the core still answers.
    assert.equal(await core.stop("quit", { expected: first, keepOnRefusal: true }), "refused");
    assert.equal(core.lastRefusal, "stale");
    assert.equal(core.status.state, "ready");
    assert.ok(core.pid !== null, "the core keeps running");
    assert.equal((await call(api.GET("/project"))).opening, second);

    // The quit for the open opening is accepted on the same control pipe.
    assert.equal(await core.stop("quit", { expected: second, keepOnRefusal: true }), "graceful");
    assert.equal(core.pid, null);
    assert.equal(core.status.state, "stopped");
    assert.equal(core.opening, undefined, "no core, no opening");
    assert.equal(core.startOpening, undefined);
  } finally {
    await core.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("a quit or an update asked while a restart runs names the same project in the restarted core", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-restart-quit-"));
  const core = new CoreProcess({
    ...developmentCore(coreDir),
    untitled: true,
    updateShutdown: true,
    env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config") },
  });
  const create = async (name: string): Promise<string> => {
    const before = core.opening;
    await call(followingClient(core.status.endpoint!).api.POST("/project/create", { body: { folder: path.join(dir, name) } }));
    await until(() => core.opening !== before, `the announcement of ${name}`);
    return core.opening!;
  };
  const quit = (expected: string) => core.stop("quit", { expected, keepOnRefusal: true });
  try {
    for (const how of ["quit", "update"] as const) {
      assert.equal((await core.start()).state, "ready");
      await until(() => core.opening !== undefined, "the startup announcement");
      const shown = await create(`shown-${how}`);
      // Asked before the old core has ended. Before: it named the ended core's opening and was refused (stale).
      const restart = core.restart(shown);
      const stop = how === "quit" ? quit(shown) : core.stopForUpdate(shown).then(() => "graceful");
      assert.equal((await restart).state, "ready");
      assert.equal(await stop, "graceful", how);
      assert.equal(core.status.state, "stopped");
    }

    // stays: another client's project was open already when the restart was asked, or is opened after it.
    await core.start();
    await until(() => core.opening !== undefined, "the startup announcement");
    const shown = await create("shown");
    const other = await create("other");
    const restart = core.restart();
    const stale = quit(shown);
    await restart;
    assert.equal(await stale, "refused", "the user did not see the project that is open");
    assert.equal(core.lastRefusal, "stale");
    await create("later");
    assert.equal(await quit(other), "refused", "another project was opened in the restarted core");
    assert.equal(core.lastRefusal, "stale");
  } finally {
    await core.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("an update refused for another opening names that reason, not jobs", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-update-opening-"));
  const core = new CoreProcess({
    ...developmentCore(coreDir),
    untitled: true,
    updateShutdown: true,
    env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config") },
  });
  try {
    assert.equal((await core.start()).state, "ready");
    await until(() => core.opening !== undefined, "the startup announcement");
    await assert.rejects(core.stopForUpdate("not-the-open-one"), /The open project changed in the meantime/);
    assert.equal(core.lastRefusal, "stale");
    assert.equal(core.status.state, "ready");
    await core.stopForUpdate();
    assert.equal(core.status.state, "stopped");
  } finally {
    await core.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("an update asked while a restart runs waits for it and stops the restarted core cleanly", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-restart-update-"));
  const core = new CoreProcess({
    ...developmentCore(coreDir),
    updateShutdown: true,
    env: { KOMADIRECTOR_CONFIG_DIR: path.join(dir, "config") },
  });
  try {
    assert.equal((await core.start()).state, "ready");
    const first = core.pid;
    const restarted: number[] = [];
    core.onStatus((status) => {
      if (status.state === "ready" && core.pid !== null && core.pid !== first) restarted.push(core.pid);
    });
    // The update is asked while the restart's shutdown is on its way: it must neither share that reply nor
    // take the old core's exit for its own clean exit, and the restarted core must not outlive it.
    const restart = core.restart();
    const update = core.stopForUpdate();
    const [restartResult, updateResult] = await Promise.allSettled([restart, update]);
    assert.equal(restartResult.status, "fulfilled", `the restart: ${String((restartResult as PromiseRejectedResult).reason ?? "")}`);
    assert.equal(updateResult.status, "fulfilled", `the update: ${String((updateResult as PromiseRejectedResult).reason ?? "")}`);
    assert.equal(restarted.length, 1, "the restart started one new core before the update asked");
    assert.equal(core.status.state, "stopped", "the update stopped the restarted core");
    assert.equal(core.pid, null);
    const pid = restarted[0];
    assert.ok(pid);
    await until(() => { try { process.kill(pid, 0); return false; } catch { return true; } }, "the restarted core to exit", 10_000);
  } finally {
    await core.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("each shutdown refusal reason has its own message", () => {
  const seen = ["jobs", "saving", "stale", "busy", null].map((reason) => shutdownRefusalMessage(reason, true));
  assert.equal(new Set(seen).size, seen.length, "no two reasons share a message");
  assert.match(shutdownRefusalMessage("jobs", true), /jobs before restarting for the update/);
  assert.match(shutdownRefusalMessage("saving", false), /Save as to finish before quitting/);
});
