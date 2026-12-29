/** The client against a real core with the fake plugins (no AI). */
import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { after, before, test } from "node:test";

import { API_VERSION, type CoreClient, CoreError, type CoreEvent, call, createCoreClient } from "../src/index.ts";
import { type LiveCore, png, sizeOf, startCore } from "./live-core.ts";

let core: LiveCore;
let client: CoreClient;

before(async () => {
  core = await startCore();
  client = createCoreClient(core.endpoint);
});

after(async () => {
  await core?.stop();
});

test("health and API version", async () => {
  const health = await call(client.api.GET("/health"));
  assert.equal(health.apiVersion, API_VERSION);
  assert.equal(health.projectOpen, false);
  await client.checkCompatible();
});

test("errors become CoreError with the core's type", async () => {
  await assert.rejects(call(client.api.GET("/project")), (e: unknown) => {
    assert.ok(e instanceof CoreError);
    assert.equal(e.type, "NoProjectOpenError");
    assert.equal(e.status, 409);
    return true;
  });
  const wrongToken = createCoreClient({ ...core.endpoint, token: "nope" });
  await assert.rejects(call(wrongToken.api.GET("/health")), { type: "UnauthorizedError", status: 401 });
  // FastAPI's own validation answer has the same body as the core's errors.
  const invalid = client.api.GET("/img/cut/{cut_id}", { params: { path: { cut_id: "c001" }, query: { w: -5 } } });
  await assert.rejects(call(invalid), { type: "RequestValidationError", status: 422 });
  const nowhere = createCoreClient({ baseUrl: "http://127.0.0.1:9", token: "x" });
  await assert.rejects(call(nowhere.api.GET("/health")), { type: "NetworkError", status: 0 });
});

test("a project, images by URL, plugins and a job with events", async () => {
  const events: CoreEvent[] = [];
  const states: string[] = [];
  const unsubscribe = client.events((e) => events.push(e), { onState: (s) => states.push(s) });
  try {
    await waitFor(() => events.some((e) => e.type === "hello"));

    const folder = join(core.workDir, "project");
    // Every change names the opening it was made for (strict W): `none` before a project is open.
    const opened = await call(client.api.POST("/project/create", { body: { folder }, headers: { "X-Project-Opening": "none" } }));
    const named = { "X-Project-Opening": opened.opening };
    assert.equal(opened.project.version, 11);
    const source = join(core.workDir, "red.png");
    await writeFile(source, png(300, 200, [200, 30, 30]));
    const imported = await call(client.api.POST("/cuts/import", { body: { files: [source] }, headers: named }));
    const cut = imported.cuts[0];
    assert.ok(cut);

    const thumb = await fetch(client.imageUrl(cut.id, 100)); // snaps to 128
    assert.equal(thumb.status, 200);
    assert.deepEqual(sizeOf(new Uint8Array(await thumb.arrayBuffer())), [128, 85]);
    const original = await fetch(client.fileUrl(cut.src, 0));
    assert.deepEqual(sizeOf(new Uint8Array(await original.arrayBuffer())), [300, 200]);

    const plugins = await call(client.api.GET("/plugins", { params: { query: { role: "preprocess" } } }));
    const tone = plugins.plugins.find((p) => p.id === "preprocess.fake-tone");
    assert.ok(tone, "the fake plugins are installed in the core's dev environment");
    assert.equal(tone.runner, "in_process");

    const job = await call(
      client.api.POST("/jobs", { body: { pluginId: tone.id, input: { image: cut.src }, settings: { grayscale: true } }, headers: named }),
    );
    await waitFor(() => events.some((e) => e.type === "job.changed" && e.job.id === job.id && e.job.state === "succeeded"));
    const done = await call(client.api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } }));
    assert.equal(done.state, "succeeded");
    const output = done.outputs[0];
    assert.ok(output);
    const toned = await fetch(client.fileUrl(output, 256));
    assert.equal(toned.status, 200);
    assert.ok(events.some((e) => e.type === "project.changed" && e.op === "cuts.import"));
    assert.deepEqual(states.slice(0, 2), ["connecting", "open"]);
  } finally {
    unsubscribe();
  }
});

async function waitFor(condition: () => boolean, timeoutMs = 10_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!condition()) {
    if (Date.now() > deadline) {
      throw new Error("condition not met in time");
    }
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}
