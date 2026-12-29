// The shell's core process follows the opening the core announces and names it when it asks the core to
// shut down, against a real core started from Node.
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { type AnnouncedProject, CoreProcess, developmentCore, shutdownRefusalMessage } from "@komadirector/shell-electron/core";

const coreDir = path.resolve(import.meta.dirname, "../../../core");

test("a refused shutdown names the real reason", () => {
  assert.match(shutdownRefusalMessage("jobs", false), /jobs before quitting/);
  assert.match(shutdownRefusalMessage("jobs", true), /before restarting for the update/);
  assert.match(shutdownRefusalMessage("saving", false), /Save as/);
  assert.match(shutdownRefusalMessage("stale", false), /changed in the meantime/);
  assert.match(shutdownRefusalMessage("jobs", "restart"), /before restarting the core/);
  // Busy is any operation the shutdown could not wait out, not only a project opening.
  assert.match(shutdownRefusalMessage("busy", false), /still finishing an operation/);
  assert.match(shutdownRefusalMessage(null, false), /core is busy/);
});

test("the core process follows the announced opening and a stale shutdown is refused", async () => {
  const config = await mkdtemp(path.join(tmpdir(), "komadirector-core-process-"));
  // As the app starts it: an untitled project at launch, and every switch announced on stdout.
  const core = new CoreProcess({ ...developmentCore(coreDir), untitled: true, env: { KOMADIRECTOR_CONFIG_DIR: config } });
  const waitFor = async (ok: () => boolean) => {
    const deadline = Date.now() + 10_000;
    while (!ok() && Date.now() < deadline) await new Promise((r) => setTimeout(r, 50));
  };
  try {
    const announced: AnnouncedProject[] = [];
    const off = core.onProject((project) => announced.push(project));
    const status = await core.start();
    assert.ok(status.endpoint, status.message ?? "core failed");
    const { baseUrl, token } = status.endpoint;
    await waitFor(() => core.opening !== undefined);
    const untitled = core.opening;
    assert.ok(untitled !== undefined && announced.some((p) => p.opening === untitled));
    const created = await fetch(`${baseUrl}/project/create`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", "X-Project-Opening": untitled },
      body: JSON.stringify({ folder: path.join(config, "project") }),
    });
    assert.equal(created.status, 200, await created.clone().text());
    const { opening } = (await created.json()) as { opening: string };
    await waitFor(() => core.opening === opening);
    assert.equal(core.opening, opening);
    assert.ok(announced.some((p) => p.opening === opening));
    off();
    // A shutdown for an opening that is no longer open is refused, and the core keeps running.
    assert.equal(await core.stop("stopped", { expected: "stale-opening", keepOnRefusal: true }), "refused");
    assert.equal(core.lastRefusal, "stale");
    assert.equal(core.opening, opening);
    // For the open one, it shuts down.
    assert.equal(await core.stop("stopped", { expected: opening, keepOnRefusal: true }), "graceful");
    assert.equal(core.opening, undefined);
  } finally {
    await core.stop();
    await rm(config, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("a quit asked while a restart runs waits for the new core's announcement and names its opening", async () => {
  // The fake core announces its project well after it is ready, so the quit is always ahead of it.
  const fixture = path.join(import.meta.dirname, "fixtures", "late-announce-core.ts");
  const core = new CoreProcess({ python: process.execPath, pythonArgs: [fixture], cwd: import.meta.dirname, untitled: true });
  const announced: (string | undefined)[] = [];
  const nextAnnouncement = () => new Promise<void>((resolve) => {
    const off = core.onProject(({ opening }) => { announced.push(opening); off(); resolve(); });
  });
  try {
    const first = nextAnnouncement();
    assert.equal((await core.start()).state, "ready");
    assert.equal(core.startOpening, undefined, "not announced yet");
    await first;
    const shown = core.opening;
    assert.ok(shown);
    assert.equal(core.startOpening, shown);
    const second = nextAnnouncement();
    const restart = core.restart(shown);
    const quit = core.stop("stopped", { expected: shown, keepOnRefusal: true });
    assert.equal((await restart).state, "ready");
    await second;
    assert.equal(await quit, "graceful", "the quit names the same project in the new core");
    assert.notEqual(announced[1], shown, "the new core has an opening of its own");
    assert.equal(core.startOpening, undefined, "no core, no opening");
  } finally {
    await core.stop();
  }
});
