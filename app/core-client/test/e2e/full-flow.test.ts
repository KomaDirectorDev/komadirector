/**
 * End to end, the way the UI will drive it: the TypeScript client against a real core process with
 * the fake plugins (no AI). page → segment → import cuts → preprocess → prompt → generate (seeded,
 * cached) → evaluate → choose → motion → upscale → render, with job state followed over the event stream and
 * every image fetched through the image URLs.
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { after, before, test } from "node:test";

import { type CoreClient, type CoreEvent, type Schema, call, createCoreClient } from "../../src/index.ts";
import { type LiveCore, corePython, sizeOf, startCore } from "../live-core.ts";

type Job = Schema<"JobView">;
type JobInput = Record<string, unknown>;

let core: LiveCore;
let client: CoreClient;
const finished = new Map<string, Job>();
let unsubscribe: () => void = () => {};

/**
 * The opening open now (`none`: no project). Every change names the opening it was made for (strict W); this
 * test acts on whatever it opened last.
 */
async function openingNow(): Promise<string> {
  const response = await fetch(`${core.endpoint.baseUrl}/project`, { headers: { Authorization: `Bearer ${core.endpoint.token}` } });
  const header = response.headers.get("X-Project-Opening");
  if (header) return header;
  if (!response.ok) return "none";
  return ((await response.json()) as { opening: string }).opening;
}

before(async () => {
  core = await startCore();
  client = createCoreClient(core.endpoint);
  client.api.use({
    async onRequest({ request }) {
      if (request.method !== "GET" && request.method !== "HEAD" && !request.headers.has("X-Project-Opening")) {
        request.headers.set("X-Project-Opening", await openingNow());
      }
      return request;
    },
  });
  let hello = false;
  unsubscribe = client.events((event: CoreEvent) => {
    if (event.type === "hello") {
      hello = true;
    } else if (event.type === "job.changed" && ["succeeded", "failed", "cancelled"].includes(event.job.state)) {
      finished.set(event.job.id, event.job);
    }
  });
  await waitFor(() => hello);
});

after(async () => {
  unsubscribe();
  await core?.stop();
});

/** Submit a job and wait for the event that says it succeeded. */
async function runJob(pluginId: string, input: JobInput, extra: { seed?: number } = {}): Promise<Job> {
  const submitted = await call(client.api.POST("/jobs", { body: { pluginId, input, ...extra } }));
  await waitFor(() => finished.has(submitted.id), 30_000);
  const job = finished.get(submitted.id);
  assert.ok(job);
  assert.equal(job.state, "succeeded", job.error ?? undefined);
  return job;
}

async function imageSize(rel: string, width = 0): Promise<[number, number]> {
  const answer = await fetch(client.fileUrl(rel, width));
  assert.equal(answer.status, 200, rel);
  return sizeOf(new Uint8Array(await answer.arrayBuffer()));
}

test("from a page to an exported video, through the client, without AI", async () => {
  // every role has a fake, installed as a plugin package would be
  const listed = await call(client.api.GET("/plugins"));
  const fakes = new Map(listed.plugins.filter((p) => p.id.split(".")[1]?.startsWith("fake-")).map((p) => [p.role, p.id]));
  assert.deepEqual(
    [...fakes.keys()].sort(),
    ["evaluate", "generate", "motion", "preprocess", "prompt", "render", "segment", "upscale"],
  );
  const fake = (role: string): string => {
    const id = fakes.get(role as Schema<"Role">);
    assert.ok(id, role);
    return id;
  };

  // a project with a small frame (the export stays quick)
  const folder = join(core.workDir, "project");
  await call(client.api.POST("/project/create", { body: { folder } }));
  const projectFile = join(folder, "project.json");
  const text = await readFile(projectFile, "utf-8");
  await writeFile(projectFile, text.replace('"width": 1080', '"width": 90').replace('"height": 1920', '"height": 160'));
  const opened = await call(client.api.POST("/project/open", { body: { folder } }));
  assert.equal(opened.project.settings.width, 90);

  // a page with four cuts, drawn by the fake package's sample
  const page = join(core.workDir, "page.png");
  execFileSync(corePython(), ["-c", "import sys; from komadirector_fake.sample import draw_page; draw_page().save(sys.argv[1])", page], {
    windowsHide: true,
  });
  const pageCut = (await call(client.api.POST("/cuts/import", { body: { files: [page] } }))).cuts[0];
  assert.ok(pageCut);

  // segment it, import the cuts in reading order, drop the page
  const seg = await runJob(fake("segment"), { page: pageCut.src });
  assert.equal(seg.outputs.length, 4);
  await call(client.api.POST("/cuts/import", { body: { files: seg.outputs.map((o) => join(folder, o)) } }));
  const project = (await call(client.api.POST("/cuts/delete", { body: { ids: [pageCut.id] } }))).project;
  const cuts = project.cuts.map((c) => c.src);
  assert.equal(cuts.length, 4);
  const thumb = await fetch(client.imageUrl(project.cuts[0]!.id, 128));
  assert.equal(thumb.status, 200);
  assert.ok(sizeOf(new Uint8Array(await thumb.arrayBuffer()))[0] <= 128);

  // preprocess every cut
  const clean: string[] = [];
  for (const cut of cuts) {
    const toned = await runJob(fake("preprocess"), { image: cut });
    clean.push(toned.outputs[0]!);
  }

  // fill the gap between the first two cuts
  const [a, b] = [clean[0]!, clean[1]!];
  const prompt = (await runJob(fake("prompt"), { cut_a: a, cut_b: b })).data as { prompt: string; negative_prompt: string };
  const genInput = { cut_a: a, cut_b: b, prompt: prompt.prompt, negative_prompt: prompt.negative_prompt, count: 3 };
  const generated = await runJob(fake("generate"), genInput, { seed: 42 });
  assert.equal(generated.outputs.length, 3);
  assert.equal(generated.seed, 42);
  const scores = new Map<string, number>();
  for (const candidate of generated.outputs) {
    const judged = await runJob(fake("evaluate"), { cut_a: a, cut_b: b, candidate });
    scores.set(candidate, (judged.data as { score: number }).score);
    assert.deepEqual(await imageSize(candidate), await imageSize(a));
  }
  const chosen = [...scores].sort((x, y) => y[1] - x[1])[0]![0];

  // the same seed comes from the cache, a new one generates anew
  const again = await runJob(fake("generate"), genInput, { seed: 42 });
  assert.equal(again.cachedFrom, generated.id);
  assert.deepEqual(again.outputs, generated.outputs);
  assert.equal((await runJob(fake("generate"), genInput, { seed: 43 })).cachedFrom, null);

  // a motion clip through the chosen in-between
  const clip = await runJob(fake("motion"), { cut_a: a, cut_b: b, middle: [chosen], duration_frames: 8, fps: 10 });
  assert.equal(clip.outputs.length, 1);

  // the clip enlarged for the timeline
  const upscaled = await runJob(fake("upscale"), { clip: clip.outputs[0]!, width: 90, height: 56 });
  assert.equal(upscaled.outputs.length, 1);

  // export the cuts with the chosen candidate between the first two
  const sequence = [clean[0]!, chosen, ...clean.slice(1)];
  const timeline = {
    items: sequence.map((image, i) => ({
      image: join(folder, image),
      duration_frames: 6,
      transition: i === 0 ? "cut" : "fade",
    })),
  };
  await writeFile(join(folder, "renders", "timeline.json"), JSON.stringify(timeline));
  const { width, height, fps } = opened.project.settings;
  const video = await runJob(fake("render"), { timeline: "renders/timeline.json", width, height, fps });
  // a video is not an image the core serves; the shell opens it from the project folder
  assert.deepEqual(sizeOf(await readFile(join(folder, video.outputs[0]!))), [90, 160]);

  // every job left a reproducible record
  const runs = (await call(client.api.GET("/runs"))).runs;
  assert.equal(runs.length, 1 + 4 + 1 + 1 + 3 + 2 + 1 + 1 + 1); // seg, tone x4, prompt, gen, eval x3, gen x2, motion, upscale, render
  assert.ok(runs.every((r) => r.state === "succeeded"));
  assert.deepEqual(new Set(runs.map((r) => r.pluginId)), new Set(fakes.values()));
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
