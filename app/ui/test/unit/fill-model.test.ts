import type { CoreEvent } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { test } from "node:test";
import type { Job } from "../../src/jobs/model.ts";
import type { Plugin } from "../../src/plugins/model.ts";
import { flipbookFrames } from "../../src/workspaces/fill/flipbook-model.ts";
import {
  type CandidateEvaluation,
  type Gap,
  type ProjectView,
  type StagingCandidate,
  acceptCandidate,
  candidateScore,
  candidatesToEvaluate,
  clampFrames,
  defaultClipFrames,
  describeClip,
  describeMotionLimits,
  enginePlugins,
  evaluationsByCandidate,
  gapClassifier,
  fittedClipSize,
  gapClips,
  gapUpscales,
  isClipCandidate,
  keyFrameHint,
  isVideoFile,
  refusedPromptTexts,
  routedEngine,
  suggestRoute,
  formatScore,
  sortCandidates,
  activeGapList,
  firstUnfilledGap,
  gapJobs,
  gapKey,
  gapPositions,
  gapStatusSummary,
  keyFraction,
  keyMoveRange,
  clampKeyTime,
  movedKeyFrames,
  proposedSteps,
  readIntent,
  writeIntent,
  gapTag,
  generationTiming,
  latestJob,
  moveChosen,
  preferredPlugin,
  removeChosen,
  gapRecord,
  resolveActiveGap,
  resolveShownGap,
  splitPluginRef,
  stagingCandidates,
  waitForJobResult,
} from "../../src/workspaces/fill/model.ts";

test("flipbook walks active leaves, shares cut endpoints and holds frames at intent marks", () => {
  const { project } = sampleProject();
  const root = project.gaps[0]!;
  const child = (after: string, before: string) => ({
    ...root, id: `${after}:${before}`, after, before, parentId: root.id, children: [],
  });
  root.children = [
    { ...child("c001", "k1"), pairNote: "boils" },
    { ...child("k1", "c002"), children: [child("k1", "k2"), child("k2", "c002")] },
  ];
  project.keys = [
    { id: "k2", kind: "cut", source: "c003", depth: 1, timeFrames: 4, parentGapId: "k1:c002", runId: null },
    { id: "k1", kind: "output", source: "runs/r1/key1.png", depth: 0, timeFrames: 5, parentGapId: root.id, runId: "r1" },
  ];
  const pairs = activeGapList({ project });
  const frames = flipbookFrames(project, pairs);
  assert.deepEqual(frames.map(({ id }) => id), ["c001", "k1", "k2", "c002", "c003"]);
  assert.deepEqual(frames.map(({ ticks }) => ticks), [1, 1, 1, 1, 1]);
  assert.deepEqual(frames[0]!.transition, { before: "k1", note: "boils" });
  assert.deepEqual(frames[2]!.source, { kind: "cut", cutId: "c003", derived: false });
  assert.equal(frames.at(-1)!.transition, null);

  root.intent = { steps: [{ at: 0.5, text: "turns" }, { at: 0.9, text: "stops" }] };
  Object.assign(root, { intentKeyIds: ["k1", "k2"] });
  const timed = flipbookFrames(project, [pairs[0]!]);
  assert.deepEqual(timed.map(({ ticks }) => Math.round(ticks * 10)), [15, 12, 10, 10]);
  root.intent = { steps: [{ at: 0.3, text: "turns" }] };
  Object.assign(root, { intentKeyIds: [] });
  const unlinked = flipbookFrames(project, [pairs[0]!]);
  assert.deepEqual(unlinked.map(({ ticks }) => Math.round(ticks * 10)), [10, 10, 21, 10]);
});

function sampleProject(): ProjectView {
  return {
    folder: "/tmp/proj",
    untitled: false,
    hasContent: true,
    timelineOutOfDate: false,
    cutSoftLimit: 500,
    session: "s1",
    revision: 0,
    opening: "w1",
    jobScope: "w1",
    promptWrites: [], cutWork: {}, undo: null, redo: null,
    activeGaps: [
      ["c001", "c002"],
      ["c002", "c003"],
    ],
    project: {
      version: 3,
      settings: { width: 1080, height: 1920, fps: 30 },
      cuts: [
        { id: "c001", src: "cuts/c001.png", name: "p1", derived: null, preprocess: [] },
        { id: "c002", src: "cuts/c002.png", name: "p2", derived: null, preprocess: [] },
        { id: "c003", src: "cuts/c003.png", name: "p3", derived: null, preprocess: [] },
      ],
      gaps: [
        {
          id: "c001:c002",
          after: "c001",
          before: "c002",
          parentId: null,
          leftKey: "c001",
          rightKey: "c002",
          children: [],
          intent: null,
          pairNote: null,
          gapClass: null,
          transition: null,
          clip: null,
          intentKeyIds: [],
          prompt: { text: "transition", by: "prompt.template@1.0.0", negative: "" },
          runs: [
            {
              plugin: "generate.fake-blend@1.0.0",
              settings: { spread: 0.6 },
              seed: 10,
              outputs: ["runs/r1/candidate_00.png", "runs/r1/candidate_01.png"],
              elapsedSec: 0.4,
            },
            {
              plugin: "generate.fake-blend@1.0.0",
              settings: { spread: 0.8 },
              seed: 11,
              outputs: ["runs/r2/candidate_00.png", "runs/r1/candidate_01.png"],
              elapsedSec: 0.5,
            },
          ],
          chosen: ["runs/r1/candidate_00.png"],
        },
        {
          id: "c003:c001",
          after: "c003",
          before: "c001",
          parentId: null,
          leftKey: "c003",
          rightKey: "c001",
          children: [],
          intent: null,
          pairNote: null,
          gapClass: null,
          transition: null,
          clip: null,
          intentKeyIds: [],
          prompt: { text: "inactive gap", by: null, negative: "" },
          runs: [],
          chosen: [],
        },
      ],
      keys: [],
      pages: [],
      timeline: [],
    },
  };
}

function makeJob(id: string, state: Job["state"], extra: Partial<Job> = {}): Job {
  return {
    id,
    pluginId: "generate.fake-blend",
    pluginVersion: "1.0.0",
    role: "generate",
    resource: "cpu",
    tag: gapTag("c001", "c002"),
    state,
    cancelRequested: false,
    progress: 0.4,
    message: "",
    seed: 1,
    outputDir: `runs/${id}`,
    createdAt: "2026-12-07T00:00:00Z",
    startedAt: null,
    finishedAt: null,
    outputs: [],
    data: {},
    model: null,
    error: null,
    cachedFrom: null,
    retryOf: null,
    stage: "final",
    follows: null,
    settingsDiff: {},
    elapsedSec: null,
    opening: null,
    jobScope: null,
    cutId: null,
    saveError: null,
    ...extra,
  };
}

test("activeGapList pairs adjacent cuts and ignores inactive gaps", () => {
  const gaps = activeGapList(sampleProject());
  assert.equal(gaps.length, 2);
  assert.equal(gaps[0]?.key, gapKey("c001", "c002"));
  assert.equal(gaps[0]?.depth, 0);
  assert.equal(gaps[0]?.gap?.prompt.text, "transition");
  assert.equal(gaps[1]?.key, gapKey("c002", "c003"));
  assert.equal(gaps[1]?.depth, 0);
  assert.equal(gaps[1]?.gap, null);

  assert.equal(resolveActiveGap(gaps, ["c002", "c003"])?.key, "c002->c003");
  assert.equal(resolveActiveGap(gaps, ["c003", "c001"])?.key, "c001->c002");
  assert.equal(resolveActiveGap([], null), null);
});

test("the gap on screen stays while it exists and nothing else is chosen", () => {
  const before = activeGapList(sampleProject());
  const project = sampleProject();
  project.project.cuts.unshift(project.project.cuts.pop()!);
  const after = activeGapList(project);
  const shown = { opening: "w1", choice: null, gap: ["c001", "c002"] as const };
  assert.equal(resolveShownGap(before, null, null, "w1")?.key, "c001->c002");
  assert.equal(resolveShownGap(after, null, shown, "w1")?.key, "c001->c002", "a cut came in front of it");
  assert.equal(resolveShownGap(after, null, shown, "w2")?.key, "c003->c001", "another project starts at its first gap");
  assert.equal(resolveShownGap(after, ["c003", "c001"], shown, "w1")?.key, "c003->c001", "the user chose another one");
  assert.equal(resolveShownGap(after, null, { ...shown, gap: ["c002", "c003"] }, "w1")?.key, "c003->c001", "it is gone");
});

test("a gap's record is found by its key, also when it is not shown or lies in another gap", () => {
  const { gaps } = sampleProject().project;
  const nested = [{ ...gaps[0]!, children: [{ ...gaps[0]!, after: "c001", before: "k0001" }] }, gaps[1]!];
  assert.equal(gapRecord(nested, "c003->c001"), nested[1]);
  assert.equal(gapRecord(nested, "c001->k0001"), nested[0]!.children[0]);
  assert.equal(gapRecord(nested, "c002->c003"), null);
});

test("activeGapList lists nested child gaps recursively and resolves key endpoints", () => {
  const view = sampleProject();
  const root = view.project.gaps[0]!;
  const makeChild = (id: string, after: string, before: string, parentId: string): Gap => ({
    ...root,
    id,
    after,
    before,
    parentId,
    leftKey: after,
    rightKey: before,
    children: [],
    chosen: [],
    runs: [],
    gapClass: null,
    transition: null,
  });
  const left = makeChild("k0001:left", "c001", "k0001", root.id!);
  const right = makeChild("k0001:right", "k0001", "c002", root.id!);
  const grandLeft = makeChild("k0002:left", "c001", "k0002", left.id!);
  const grandRight = makeChild("k0002:right", "k0002", "k0001", left.id!);
  left.children = [grandLeft, grandRight];
  root.children = [left, right];
  view.project.keys = [
    { id: "k0001", kind: "output", source: "runs/r1/candidate_00.png", timeFrames: 15, depth: 0, runId: "r1", parentGapId: root.id },
    { id: "k0002", kind: "output", source: "runs/r2/candidate_00.png", timeFrames: 6, depth: 1, runId: "r2", parentGapId: left.id },
  ];

  const gaps = activeGapList(view);
  assert.deepEqual(
    gaps.map((g) => [g.key, g.index, g.depth]),
    [
      ["c001->c002", 0, 0],
      ["c001->k0001", 0, 1],
      ["c001->k0002", 0, 2],
      ["k0002->k0001", 0, 2],
      ["k0001->c002", 0, 1],
      ["c002->c003", 1, 0],
    ],
  );

  // Endpoint resolution for cut vs key endpoints.
  const leftPair = resolveActiveGap(gaps, ["c001", "k0001"])!;
  assert.equal(leftPair.after.kind, "cut");
  assert.equal(leftPair.after.imagePath, "cuts/c001.png");
  assert.deepEqual(leftPair.after.imageSource, { kind: "cut", cutId: "c001", derived: false });
  assert.equal(leftPair.before.kind, "key");
  assert.equal(leftPair.before.imagePath, "runs/r1/candidate_00.png");
  assert.deepEqual(leftPair.before.imageSource, { kind: "file", relPath: "runs/r1/candidate_00.png" });

  const grandRightPair = resolveActiveGap(gaps, ["k0002", "k0001"])!;
  assert.equal(grandRightPair.after.kind, "key");
  assert.equal(grandRightPair.before.kind, "key");
  assert.equal(grandRightPair.after.imagePath, "runs/r2/candidate_00.png");
  assert.equal(grandRightPair.before.imagePath, "runs/r1/candidate_00.png");

  // Status summary & gapJobs work for child gaps.
  const childJobs = [makeJob("j-child", "running", { progress: 0.4, tag: gapTag("c001", "k0001") })];
  assert.deepEqual(gapStatusSummary(leftPair, gapJobs(childJobs, "c001", "k0001")), { text: "40%", tone: "run" });

  // gapPositions resolves child and grandchild spans even without a saved timeline.
  const leftUntimed = gapPositions(view.project, leftPair);
  assert.equal(leftUntimed.start, undefined);
  assert.equal(leftUntimed.end, undefined);
  assert.equal(leftUntimed.span, 15);
  assert.deepEqual(leftUntimed.keys.map((k) => [k.id, k.frameInGap]), [["k0002", 6]]);
  assert.equal(keyMoveRange(leftPair, leftUntimed, "k0002")?.max, 14);

  const grandRightUntimed = gapPositions(view.project, grandRightPair);
  assert.equal(grandRightUntimed.span, 9);

  const rightPair = resolveActiveGap(gaps, ["k0001", "c002"])!;
  assert.equal(gapPositions(view.project, rightPair).span, undefined);

  // With a saved timeline, start, end, and span are all resolved for child and grandchild gaps.
  view.project.timeline = [
    { ref: "c001", timeFrames: 0, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
    { ref: "c002", timeFrames: 60, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
  ];
  const leftTimed = gapPositions(view.project, leftPair);
  assert.equal(leftTimed.start, 30);
  assert.equal(leftTimed.end, 45);
  assert.equal(leftTimed.span, 15);

  const rightTimed = gapPositions(view.project, rightPair);
  assert.equal(rightTimed.start, 45);
  assert.equal(rightTimed.end, 60);
  assert.equal(rightTimed.span, 15);

  const grandRightTimed = gapPositions(view.project, grandRightPair);
  assert.equal(grandRightTimed.start, 36);
  assert.equal(grandRightTimed.end, 45);
  assert.equal(grandRightTimed.span, 9);
});

test("keyFrameHint says what is missing and what the frame does to the gap", () => {
  const view = sampleProject();
  const path = "runs/r1/candidate_00.png";
  view.project.gaps[0]!.chosen = [path, "runs/r1/candidate_01.png"];
  const hint = (span: number | undefined, frame: number, chosen = path, pair = activeGapList(view)[0]!) =>
    keyFrameHint(view, pair, span, chosen, frame);

  assert.equal(hint(30, 12), "The gap is 30 frames long.");
  // Each image needs a frame on its side of the key, and the key one too.
  const tight = "The gap is 30 frames long now. It can get longer when one side of a key has more images than frames, as here.";
  const second = "runs/r1/candidate_01.png";
  assert.deepEqual([28, 29].map((frame) => hint(30, frame)), ["The gap is 30 frames long.", tight]);
  assert.deepEqual([1, 29].map((frame) => hint(30, frame, second)), ["The gap is 30 frames long.", "The gap is 30 frames long."]);
  view.project.gaps[0]!.chosen = [path, "runs/r1/candidate_02.png", second];
  assert.deepEqual([1, 2].map((frame) => hint(30, frame, second)), [tight, "The gap is 30 frames long."]);
  view.project.gaps[0]!.chosen = [path, second];
  // In a split gap the images around it count as well.
  assert.equal(hint(30, 12, path, { ...activeGapList(view)[0]!, depth: 1 }),
    "The gap is 30 frames long now. It can get longer when one side of a key has more images than frames.");
  for (const frame of [0, 30, 1.5, Number.NaN]) assert.equal(hint(30, frame), "The gap is 30 frames long: type a frame from 1 to 29.");
  assert.equal(hint(1, 1), "The gap is 1 frame long, too short for a key.");

  const ask = "Type the frame where the key starts, 1 or more. The length of the gap is not known";
  view.project.timeline = [];
  assert.equal(hint(undefined, 0), `${ask} yet: open Timeline to set it.`);
  view.project.timeline = [{ ref: "c001", timeFrames: 0, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null }];
  view.timelineOutOfDate = true;
  assert.equal(hint(undefined, -1), `${ask} yet: rebuild the timeline to set it.`);
  view.timelineOutOfDate = false;
  assert.equal(hint(undefined, 0), `${ask}.`);

  assert.equal(hint(undefined, 60), "This makes the gap 60 frames (2.0 s) longer: c001 is held until the key.");
  assert.equal(hint(undefined, 1), "This makes the gap 1 frame (0.0 s) longer: c001 is held until the key.");
  // Another image plays before the key, or the gap starts at a key: not all of it is new.
  assert.equal(hint(undefined, 60, "runs/r1/candidate_01.png"), "This makes the gap more than 60 frames (2.0 s) long.");
  assert.equal(hint(undefined, 60, path, { ...activeGapList(view)[0]!, depth: 1 }), "This makes the gap more than 60 frames (2.0 s) long.");

  view.project.gaps[0]!.transition = "fade";
  assert.equal(hint(undefined, 60), "The timeline plays a fade transition here; the key is kept but not played.");
  assert.match(hint(undefined, 0), /^Type the frame where the key starts, 1 or more\. The timeline plays a fade/);
  // The saved length still limits the frame, but it is not what will play.
  const fade = "The timeline plays a fade transition here; the key is kept but not played.";
  assert.deepEqual([1, 29, 30].map((frame) => hint(30, frame)), [fade, fade, `Type a frame from 1 to 29. ${fade}`]);
  assert.equal(hint(1, 1), `The gap is too short for a key. ${fade}`);
});

test("firstUnfilledGap finds the first gap with nothing chosen, else the first gap", () => {
  const gaps = activeGapList(sampleProject());
  assert.equal(firstUnfilledGap(gaps)?.key, "c002->c003", "c001->c002 has a chosen in-between");
  const allChosen = gaps.map((g) => ({ ...g, gap: { ...gaps[0]!.gap!, chosen: ["runs/r1/candidate_00.png"] } }));
  assert.equal(firstUnfilledGap(allChosen)?.key, "c001->c002", "every gap filled: the first gap");
  const secondOpen = allChosen.map((g, i) => (i === 1 ? { ...g, gap: null } : g));
  assert.equal(firstUnfilledGap(secondOpen)?.key, "c002->c003");
  assert.equal(firstUnfilledGap([]), null);
});

test("stagingCandidates orders newest run first and deduplicates output paths", () => {
  const gaps = activeGapList(sampleProject());
  const candidates = stagingCandidates(gaps[0]!.gap);
  assert.deepEqual(
    candidates.map((c) => [c.path, c.seed]),
    [
      ["runs/r2/candidate_00.png", 11],
      ["runs/r1/candidate_01.png", 11],
      ["runs/r1/candidate_00.png", 10],
    ],
  );
  assert.deepEqual(stagingCandidates(null), []);
});

test("chosen sequence helpers accept, move, and remove cleanly", () => {
  let chosen = acceptCandidate([], "a.png");
  chosen = acceptCandidate(chosen, "b.png");
  chosen = acceptCandidate(chosen, "a.png");
  assert.deepEqual(chosen, ["a.png", "b.png"]);
  assert.deepEqual(moveChosen(chosen, 0, 1), ["b.png", "a.png"]);
  assert.deepEqual(moveChosen(chosen, 0, -1), ["a.png", "b.png"]);
  assert.deepEqual(removeChosen(chosen, "a.png"), ["b.png"]);
});

test("gapJobs, latestJob, and gapStatusSummary track live job status", () => {
  const gaps = activeGapList(sampleProject());
  const jobs = [
    makeJob("j1", "succeeded", { role: "prompt", tag: gapTag("c002", "c003") }),
    makeJob("j2", "running", { progress: 0.75, tag: gapTag("c002", "c003") }),
  ];
  const forSecond = gapJobs(jobs, "c002", "c003");
  assert.equal(forSecond.length, 2);
  assert.equal(latestJob(forSecond, "prompt")?.id, "j1");
  assert.deepEqual(gapStatusSummary(gaps[1]!, forSecond), { text: "75%", tone: "run" });
  assert.deepEqual(gapStatusSummary(gaps[0]!, []), { text: "✓1", tone: "ok" });
});

test("preferredPlugin prefers ready matching IDs and splitPluginRef parses versions", () => {
  const mk = (id: string, role: Plugin["role"], unavailableReason: string | null = null) =>
    ({ id, role, unavailableReason }) as Plugin;
  const plugins = [
    mk("prompt.fake-template", "prompt"),
    mk("prompt.template", "prompt", "offline"),
    mk("prompt.other", "prompt"),
  ];
  assert.equal(preferredPlugin(plugins, "prompt", ["prompt.template", "prompt.fake-template"])?.id, "prompt.fake-template");
  assert.deepEqual(splitPluginRef("generate.fake-blend@1.0.0"), { id: "generate.fake-blend", version: "1.0.0" });
  assert.deepEqual(splitPluginRef("legacy"), { id: "legacy", version: null });
});

test("waitForJobResult settles via initial GET, WebSocket events, or AbortController", async () => {
  // 1. Immediate cache hit returned by initial GET unsubscribes cleanly.
  let unsubscribed = 0;
  const cached = await waitForJobResult(
    async (id) => makeJob(id, "succeeded"),
    () => () => {
      unsubscribed++;
    },
    "job-cached",
  );
  assert.equal(cached.state, "succeeded");
  assert.equal(unsubscribed, 1);

  // 2. Queued on GET, then finished via WebSocket job.changed event.
  const emitter: { send: ((event: CoreEvent) => void) | null } = { send: null };
  let eventUnsubscribed = 0;
  const pending = waitForJobResult(
    async (id) => makeJob(id, "queued"),
    (onEvent) => {
      emitter.send = onEvent;
      return () => {
        eventUnsubscribed++;
      };
    },
    "job-event",
  );
  await Promise.resolve();
  assert.ok(emitter.send);
  emitter.send({ type: "job.changed", job: makeJob("other-job", "succeeded") });
  emitter.send({ type: "job.changed", job: makeJob("job-event", "succeeded") });
  const finished = await pending;
  assert.equal(finished.id, "job-event");
  assert.equal(finished.state, "succeeded");
  assert.equal(eventUnsubscribed, 1);

  // 3. Aborting (e.g. project switch) rejects with AbortError and unsubscribes.
  const controller = new AbortController();
  let abortedUnsubscribed = 0;
  const aborted = waitForJobResult(
    async (id) => makeJob(id, "running"),
    () => () => {
      abortedUnsubscribed++;
    },
    "job-abort",
    { signal: controller.signal },
  );
  controller.abort();
  await assert.rejects(aborted, (err: Error) => err.name === "AbortError");
  assert.equal(abortedUnsubscribed, 1);
});

test("waitForJobResult re-checks the job when the event stream opens", async () => {
  // The job finishes after the first GET but before the stream connects: no event ever arrives.
  const states: Job["state"][] = ["running", "succeeded"];
  let gets = 0;
  const opener: { open: (() => void) | null } = { open: null };
  const pending = waitForJobResult(
    async (id) => makeJob(id, states[Math.min(gets++, states.length - 1)] ?? "running"),
    (_onEvent, onOpen) => {
      opener.open = onOpen;
      return () => {};
    },
    "job-missed",
    { timeoutMs: 1_000 },
  );
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(opener.open);
  opener.open();
  const finished = await pending;
  assert.equal(finished.state, "succeeded");
  assert.equal(gets, 2);

  // Without any event or open, the timeout names the job.
  await assert.rejects(
    waitForJobResult(async (id) => makeJob(id, "running"), () => () => {}, "job-slow", { timeoutMs: 10 }),
    /Timed out waiting for job job-slow/,
  );
});

test("waitForJobResult counts timeoutMs only after the job starts running, not while queued", async () => {
  const emitter: { send: ((event: CoreEvent) => void) | null } = { send: null };
  const pending = waitForJobResult(
    async (id) => makeJob(id, "queued"),
    (onEvent) => {
      emitter.send = onEvent;
      return () => {};
    },
    "job-queued-long",
    { timeoutMs: 30 },
  );
  // Wait longer than timeoutMs while the job is still queued: it must not time out.
  await new Promise((resolve) => setTimeout(resolve, 70));
  assert.ok(emitter.send);
  emitter.send({ type: "job.changed", job: makeJob("job-queued-long", "running") });
  emitter.send({ type: "job.changed", job: makeJob("job-queued-long", "succeeded") });
  const finished = await pending;
  assert.equal(finished.state, "succeeded");

  // Once it enters running, the timeout starts and fires if it stays running past timeoutMs.
  const stuckEmitter: { send: ((event: CoreEvent) => void) | null } = { send: null };
  const stuck = waitForJobResult(
    async (id) => makeJob(id, "queued"),
    (onEvent) => {
      stuckEmitter.send = onEvent;
      return () => {};
    },
    "job-stuck-running",
    { timeoutMs: 25 },
  );
  await new Promise((resolve) => setTimeout(resolve, 50));
  stuckEmitter.send?.({ type: "job.changed", job: makeJob("job-stuck-running", "running") });
  await assert.rejects(stuck, /Timed out waiting for job job-stuck-running/);
});


test("resolves linked step times and retains manual positions without a timeline", () => {
  const key = { id: "k0001", kind: "output" as const, source: "runs/r1/a.png", timeFrames: 18, frameInGap: 18, depth: 0, runId: "r1", parentGapId: "c001:c002" };
  const positions = { keys: [key], start: 6, end: 30, span: 24, fps: 30 };
  const draft = {
    ...readIntent(null),
    keep: " umbrella \n\n red boots",
    steps: [{ text: " turns ", at: 0.5, keyId: key.id }, { text: " ", at: 0.2, keyId: null }],
  };
  assert.equal(keyFraction(key, positions), 0.75);
  assert.deepEqual(writeIntent(draft, positions), {
    intent: { description: "", camera: "", keep: ["umbrella", "red boots"], avoid: [], steps: [{ at: 0.75, text: "turns" }] },
    keyIds: [key.id],
  });
  assert.equal(writeIntent(draft, { ...positions, end: undefined, span: undefined }).intent.steps[0]?.at, 0.5);
  assert.deepEqual(generationTiming(draft, positions), { time_sec: 0.8, prev_time_sec: 0.2, next_time_sec: 1 });
  assert.deepEqual(generationTiming(draft, { ...positions, end: undefined, span: undefined }),
    { time_sec: 0.8, prev_time_sec: 0.2, next_time_sec: null });
  assert.deepEqual(proposedSteps([null, { at: 2, text: "noise" }, { at: 0.4, text: " lingers " }]),
    [{ at: 0.4, text: "lingers" }]);
});

test("adds nested offsets from the root gap and converts them to timeline time", () => {
  const view = sampleProject();
  const root = view.project.gaps[0]!;
  root.children = [{ ...root, id: "right", after: "k0001", parentId: root.id, children: [] }];
  const key = { id: "k0001", kind: "output" as const, source: "runs/r1/a.png", timeFrames: 12, depth: 0, runId: "r1", parentGapId: root.id };
  view.project.keys = [key, { ...key, id: "k0002", timeFrames: 7, depth: 1, parentGapId: "right" }];
  view.project.timeline = [
    { ref: "c001", timeFrames: 6, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
    { ref: "c001", timeFrames: 36, durationFrames: 12, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
    { ref: "runs/r1/a.png", timeFrames: 48, durationFrames: 18, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
    { ref: "c002", timeFrames: 66, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
  ];
  const positions = gapPositions(view.project, activeGapList(view)[0]!);
  assert.equal(positions.start, 36);
  assert.equal(positions.end, 66);
  assert.deepEqual(positions.keys.map((key) => key.frameInGap), [12, 19]);
  assert.equal(keyFraction(positions.keys[1]!, positions), 19 / 30);
  const draft = { ...readIntent(root), steps: [{ text: "Turns", at: 0.5, keyId: "k0002" }] };
  assert.equal(generationTiming(draft, positions)?.time_sec, 55 / 30);
});

test("a key moves between its left neighbour and its parent gap's end, carrying its right child's keys", () => {
  const view = sampleProject();
  const root = view.project.gaps[0]!;
  const child = (id: string, after: string, before: string) => ({ ...root, id, after, before, parentId: root.id, children: [] });
  root.children = [child("left", "c001", "k0001"), child("right", "k0001", "c002")];
  root.children[0]!.children = [child("left-a", "c001", "k0003"), child("left-b", "k0003", "k0001")];
  const key = { id: "k0001", kind: "output" as const, source: "runs/r1/a.png", timeFrames: 12, depth: 0, runId: "r1", parentGapId: root.id };
  view.project.keys = [
    key,
    { ...key, id: "k0002", source: "runs/r1/b.png", timeFrames: 7, depth: 1, parentGapId: "right" },
    { ...key, id: "k0003", source: "runs/r1/c.png", timeFrames: 5, depth: 1, parentGapId: "left" },
  ];
  view.project.timeline = [
    { ref: "c001", timeFrames: 0, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
    { ref: "c002", timeFrames: 60, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
  ];
  const pair = activeGapList(view)[0]!;
  const positions = gapPositions(view.project, pair);
  assert.deepEqual(positions.keys.map((item) => [item.id, item.frameInGap]), [["k0003", 5], ["k0001", 12], ["k0002", 19]]);

  // k0001 stops after k0003 (frame 5) and where k0002, 7 frames later, would reach the end (30).
  const range = keyMoveRange(pair, positions, "k0001")!;
  assert.deepEqual(range, { keyId: "k0001", timeFrames: 12, parentStart: 0, min: 6, max: 22, carried: ["k0002"] });
  assert.equal(clampKeyTime(range, -4), 6);
  assert.equal(clampKeyTime(range, 99), 22);
  assert.equal(clampKeyTime(range, 10.4), 10);
  assert.deepEqual([...movedKeyFrames(positions, range, 15)], [["k0003", 5], ["k0001", 15], ["k0002", 22]]);

  // k0002's gap starts at k0001: its offset runs from 1 to the root end (30 - 12 - 1).
  assert.deepEqual(keyMoveRange(pair, positions, "k0002"), { keyId: "k0002", timeFrames: 7, parentStart: 12, min: 1, max: 17, carried: [] });
  // k0003's gap ends at k0001.
  assert.deepEqual(keyMoveRange(pair, positions, "k0003"), { keyId: "k0003", timeFrames: 5, parentStart: 0, min: 1, max: 11, carried: [] });
  assert.equal(keyMoveRange(pair, positions, "nope"), undefined);

  // Without a timeline the root end is unknown, so only the lower bound holds.
  const untimed = gapPositions({ ...view.project, timeline: [] }, pair);
  assert.equal(keyMoveRange(pair, untimed, "k0001")?.max, undefined);
  assert.equal(clampKeyTime(keyMoveRange(pair, untimed, "k0001")!, 500), 500);
  assert.equal(keyMoveRange(pair, untimed, "k0003")?.max, 11);
});

test("nested keys without an offset keep tree order and leave room for each other", () => {
  const view = sampleProject();
  const root = view.project.gaps[0]!;
  const child = (id: string, after: string, before: string, parentId: string | null): Gap =>
    ({ ...root, id, after, before, parentId, children: [] });
  const k1Left = child("k0001:left", "c001", "k0001", root.id);
  const k1Right = child("k0001:right", "k0001", "c002", root.id);
  const k2Left = child("k0002:left", "c001", "k0002", k1Left.id);
  const k2Right = child("k0002:right", "k0002", "k0001", k1Left.id);
  k1Left.children = [k2Left, k2Right];
  root.children = [k1Left, k1Right];
  const baseKey = { id: "k0001", kind: "output" as const, source: "runs/r1/a.png", timeFrames: 0, depth: 0, runId: "r1", parentGapId: root.id };
  view.project.keys = [
    baseKey,
    { ...baseKey, id: "k0002", source: "runs/r1/b.png", depth: 1, parentGapId: k1Left.id },
  ];
  view.project.timeline = [];
  const pair = activeGapList(view)[0]!;
  const beforeBuild = gapPositions(view.project, pair);
  assert.deepEqual(beforeBuild.keys.map((k) => k.id), ["k0002", "k0001"]);
  assert.equal(keyMoveRange(pair, beforeBuild, "k0001")?.min, 2);
  assert.equal(keyMoveRange(pair, beforeBuild, "k0001")?.max, undefined);
  assert.equal(keyMoveRange(pair, beforeBuild, "k0002")?.min, 1);
  assert.equal(keyMoveRange(pair, beforeBuild, "k0002")?.max, undefined);

  // After a build (span 30), k0001 can sit at 2..29 and k0002 at 1..28.
  view.project.timeline = [
    { ref: "c001", timeFrames: 0, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
    { ref: "c002", timeFrames: 60, durationFrames: 30, motion: "static", transition: "cut", focus: null, edited: [], kind: "image", fit: null, retime: null },
  ];
  const afterBuild = gapPositions(view.project, pair);
  assert.equal(keyMoveRange(pair, afterBuild, "k0001")?.min, 2);
  assert.equal(keyMoveRange(pair, afterBuild, "k0001")?.max, 29);
  assert.equal(keyMoveRange(pair, afterBuild, "k0002")?.min, 1);
  assert.equal(keyMoveRange(pair, afterBuild, "k0002")?.max, 28);

  // Third level: k0003 in k0002's right child at offset 5 means k0001 needs at least 7 frames.
  k2Right.children = [
    child("k0003:left", "k0002", "k0003", k2Right.id),
    child("k0003:right", "k0003", "k0001", k2Right.id),
  ];
  view.project.keys.push({ ...baseKey, id: "k0003", source: "runs/r1/c.png", timeFrames: 5, depth: 2, parentGapId: k2Right.id });
  const threeLevels = gapPositions({ ...view.project, timeline: [] }, pair);
  assert.deepEqual(threeLevels.keys.map((k) => k.id), ["k0002", "k0003", "k0001"]);
  assert.equal(keyMoveRange(pair, threeLevels, "k0001")?.min, 7);
  assert.equal(keyMoveRange(pair, threeLevels, "k0001")?.max, undefined);
});

// ------------------------------------------------------------------ evaluations (FR-13)

const verdict = (candidate: string, plugin: string, score: number | null, comment: string | null = null): CandidateEvaluation => ({
  candidate,
  plugin,
  score,
  comment,
  checklist: [],
  runId: `${plugin}-${candidate}`,
  finishedAt: null,
});

const cand = (path: string): StagingCandidate => ({ path, plugin: "generate.fake-blend@1.0.0", seed: 1, elapsedSec: null, runIndex: 0 });

test("evaluationsByCandidate groups verdicts per candidate in plugin order", () => {
  const grouped = evaluationsByCandidate([verdict("a", "evaluate.z@1", 0.1), verdict("b", "evaluate.x@1", 0.2), verdict("a", "evaluate.m@1", 0.3)]);
  assert.deepEqual([...grouped.keys()], ["a", "b"]);
  assert.deepEqual(grouped.get("a")!.map((e) => e.plugin), ["evaluate.m@1", "evaluate.z@1"]);
});

test("candidateScore prefers the named plugin and otherwise averages the scores", () => {
  const list = [verdict("a", "evaluate.x@1", 0.2), verdict("a", "evaluate.y@2", 0.6), verdict("a", "evaluate.z@1", null)];
  assert.equal(candidateScore(undefined), null);
  assert.equal(candidateScore([verdict("a", "evaluate.z@1", null)]), null);
  assert.ok(Math.abs(candidateScore(list)! - 0.4) < 1e-9);
  assert.equal(candidateScore(list, "evaluate.y"), 0.6);
  // a plugin without a score falls back to the average
  assert.ok(Math.abs(candidateScore(list, "evaluate.z")! - 0.4) < 1e-9);
  assert.equal(formatScore(0.8349), "0.83");
  assert.equal(formatScore(null), "–");
});

test("sortCandidates puts the best score first, unscored last, ties in generated order", () => {
  const candidates = ["n1", "low", "hi", "n2", "tie"].map(cand);
  const byPath = evaluationsByCandidate([
    verdict("low", "evaluate.x@1", 0.1),
    verdict("hi", "evaluate.x@1", 0.9),
    verdict("tie", "evaluate.x@1", 0.1),
    verdict("n2", "evaluate.x@1", null),
  ]);
  assert.deepEqual(sortCandidates(candidates, byPath, "generated").map((c) => c.path), ["n1", "low", "hi", "n2", "tie"]);
  assert.deepEqual(sortCandidates(candidates, byPath, "score").map((c) => c.path), ["hi", "low", "tie", "n1", "n2"]);
});

test("candidatesToEvaluate picks unjudged candidates, or all of them for a re-run", () => {
  const candidates = ["a", "b"].map(cand);
  assert.deepEqual(candidatesToEvaluate([], [], "evaluate.x"), { paths: [], rerun: false });
  assert.deepEqual(candidatesToEvaluate(candidates, [], "evaluate.x"), { paths: ["a", "b"], rerun: false });
  const some = [verdict("a", "evaluate.x@1", 0.5), verdict("b", "evaluate.y@1", 0.5)];
  assert.deepEqual(candidatesToEvaluate(candidates, some, "evaluate.x"), { paths: ["b"], rerun: false });
  const all = [...some, verdict("b", "evaluate.x@1", 0.4)];
  assert.deepEqual(candidatesToEvaluate(candidates, all, "evaluate.x"), { paths: ["a", "b"], rerun: true });
});

test("gap routing: classifier, suggested engine per class, the author's override and transitions", () => {
  const mk = (id: string, role: Plugin["role"], capabilities: string[], unavailableReason: string | null = null) =>
    ({ id, role, capabilities, unavailableReason }) as Plugin;
  const plugins = [
    mk("prompt.plain", "prompt", ["intent"]),
    mk("prompt.offline", "prompt", ["gap_class"], "offline"),
    mk("prompt.fake-template", "prompt", ["gap_class"]),
    mk("generate.fake-blend", "generate", ["route_cut", "route_large_motion"]),
    mk("generate.still", "generate", []),
    mk("motion.offline", "motion", ["route_same_shot"], "offline"),
    mk("motion.fake-crossfade", "motion", ["route_same_shot"]),
    mk("evaluate.x", "evaluate", ["route_cut"]),
  ];
  assert.equal(gapClassifier(plugins, ["prompt.template", "prompt.offline"])?.id, "prompt.fake-template");
  assert.equal(gapClassifier(plugins.filter((p) => p.id !== "prompt.fake-template"), []), null);
  assert.deepEqual(enginePlugins(plugins).map((p) => p.id), [
    "generate.fake-blend", "generate.still", "motion.offline", "motion.fake-crossfade",
  ]);

  assert.deepEqual(suggestRoute(null, plugins), { engine: null, transition: false });
  assert.equal(suggestRoute("same-shot", plugins).engine?.id, "motion.fake-crossfade"); // offline skipped
  assert.equal(suggestRoute("large-motion", plugins).engine?.id, "generate.fake-blend");
  const cut = suggestRoute("cut", plugins);
  assert.equal(cut.engine?.id, "generate.fake-blend"); // an evaluate plugin is never an engine
  assert.equal(cut.transition, true);
  // no engine suits the class: a cut gap still has the transition, nothing fails
  assert.deepEqual(suggestRoute("cut", plugins.filter((p) => p.role !== "generate")), { engine: null, transition: true });

  // the suggestion is offered, never applied: without the author's choice a gap makes stills
  assert.equal(routedEngine(plugins, undefined, ["generate.still"])?.id, "generate.still");
  assert.equal(routedEngine(plugins, "motion.fake-crossfade", [])?.id, "motion.fake-crossfade");
  assert.equal(routedEngine(plugins, "generate.gone", ["generate.fake-blend"])?.id, "generate.fake-blend");
  assert.equal(routedEngine(plugins, "evaluate.x", ["generate.still"])?.id, "generate.still");

  const [pair] = activeGapList(sampleProject());
  const withTransition = { ...pair!, gap: { ...pair!.gap!, transition: "fade" as const } };
  assert.deepEqual(gapStatusSummary(withTransition, []), { text: "fade", tone: "ok" });
  const candidate = { path: "runs/x/clip.gif", seed: 1, elapsedSec: null, runIndex: 0 };
  assert.equal(isClipCandidate({ ...candidate, plugin: "motion.fake-crossfade@1.0.0" }), true);
  assert.equal(isClipCandidate({ ...candidate, plugin: "generate.fake-blend@1.0.0" }), false);
});

test("motion runs are clips, not still candidates, and are listed newest first", () => {
  const view = sampleProject();
  const gap = activeGapList(view)[0]!.gap!;
  const withClips = {
    ...gap,
    runs: [
      ...gap.runs,
      { plugin: "motion.fake-fixed-size@1.0.0", settings: {}, seed: 1, outputs: ["runs/m1/clip.gif"], elapsedSec: 0.2 },
      { plugin: "motion.comfyui-flf2v@0.1.0", settings: {}, seed: 2, outputs: ["runs/m2/clip.mp4", "runs/m1/clip.gif", "runs/m2/first.png", "runs/m2/clip.mov"], elapsedSec: null },
    ],
  };
  assert.deepEqual(stagingCandidates(withClips).map((c) => c.path), stagingCandidates(gap).map((c) => c.path));
  assert.deepEqual(gapClips(withClips).map((c) => c.path), ["runs/m2/clip.mp4", "runs/m1/clip.gif"]);
  assert.deepEqual(gapClips(null), []);
  const clipGap = { ...withClips, chosen: [], clip: { path: "runs/m1/clip.gif", plugin: null, runId: null, frames: null, fps: null, width: null, height: null, upscaled: null } };
  assert.deepEqual(gapStatusSummary({ ...activeGapList(view)[0]!, gap: clipGap }, []), { text: "clip", tone: "ok" });
  assert.equal(isVideoFile("runs/m2/clip.MP4"), true);
  assert.equal(isVideoFile("runs/m1/clip.gif"), false);
});

test("motion limits clamp frame counts and describe the native output", () => {
  const limits = { sizes: [{ width: 64, height: 40 }], minFrames: 2, maxFrames: 16, fps: 8 };
  assert.deepEqual([0, 1, 8, 16, 17, Number.NaN].map((n) => clampFrames(n, limits)), [2, 2, 8, 16, 16, 2]);
  assert.equal(clampFrames(1000, null), 1000);
  assert.equal(defaultClipFrames(limits, 30), 8);
  assert.equal(defaultClipFrames({ sizes: [], minFrames: 1, maxFrames: 12, fps: null }, 30), 12);
  assert.equal(defaultClipFrames(null, 24), 24);
  assert.equal(describeMotionLimits(limits), "64×40 (8:5) · 2–16 frames · 8 fps");
  assert.equal(describeMotionLimits({ sizes: [], minFrames: 1, maxFrames: null, fps: null }), null);
  assert.equal(describeMotionLimits(null), null);
  assert.equal(
    describeClip({ path: "runs/m1/clip.gif", plugin: null, runId: null, frames: 8, fps: 8, width: 64, height: 40, upscaled: null }),
    "8 frames · 8 fps · 64×40",
  );
});

test("upscale runs are clips of the gap, listed apart from its motion clips", () => {
  const view = sampleProject();
  const gap = activeGapList(view)[0]!.gap!;
  const withUpscales = {
    ...gap,
    runs: [
      ...gap.runs,
      { plugin: "motion.fake-fixed-size@1.0.0", settings: {}, seed: 1, outputs: ["runs/m1/clip.gif"], elapsedSec: 0.2 },
      { plugin: "upscale.fake-lanczos@1.0.0", settings: {}, seed: 2, outputs: ["runs/u1/upscaled.gif", "runs/u1/log.txt"], elapsedSec: 0.1 },
    ],
  };
  assert.deepEqual(stagingCandidates(withUpscales).map((c) => c.path), stagingCandidates(gap).map((c) => c.path));
  assert.deepEqual(gapClips(withUpscales).map((c) => c.path), ["runs/m1/clip.gif"]);
  assert.deepEqual(gapUpscales(withUpscales).map((c) => c.path), ["runs/u1/upscaled.gif"]);
  assert.deepEqual(gapUpscales(null), []);
  const candidate = { path: "runs/u1/upscaled.gif", seed: 1, elapsedSec: null, runIndex: 0 };
  assert.equal(isClipCandidate({ ...candidate, plugin: "upscale.fake-lanczos@1.0.0" }), true);
});

test("an upscaler is asked for the size the clip is drawn at", () => {
  const clip = { width: 512, height: 320 }; // ToonCrafter
  const frame = { width: 1080, height: 1920 };
  assert.deepEqual(fittedClipSize(clip, frame, "contain"), { width: 1080, height: 675 });
  assert.deepEqual(fittedClipSize(clip, frame, "cover"), { width: 3072, height: 1920 });
  assert.deepEqual(fittedClipSize({ width: 1, height: 1000 }, { width: 10, height: 10 }, "contain"), { width: 1, height: 10 });
});

test("refusedPromptTexts names each gap and text that is not saved, the gap on screen first", () => {
  const [first, second] = activeGapList(sampleProject());
  const full = "No space left on device.";
  assert.deepEqual(refusedPromptTexts([], first!.key), []);
  assert.deepEqual(
    refusedPromptTexts([
      { gap: second!, negative: true, reason: "busy" },
      { gap: first!, negative: false, reason: full },
      { gap: first!, negative: true, reason: full },
    ], first!.key),
    [
      "The prompt and the negative prompt are not saved: No space left on device. The text stays in its field.",
      "The negative prompt of c002→c003 is not saved: busy. The text stays in its field.",
    ],
  );
});

test("gapStatusSummary says a gap's candidates are not saved", () => {
  const gaps = activeGapList(sampleProject());
  const unsaved = makeJob("j1", "succeeded", { tag: gapTag("c002", "c003"), saveError: "the results could not be saved" });
  assert.deepEqual(gapStatusSummary(gaps[1]!, [unsaved]), { text: "not saved", tone: "bad" });
  assert.deepEqual(gapStatusSummary(gaps[0]!, [{ ...unsaved, tag: gapTag("c001", "c002") }]), { text: "not saved", tone: "bad" });
  const running = makeJob("j2", "running", { progress: 0.5, tag: gapTag("c002", "c003") });
  assert.deepEqual(gapStatusSummary(gaps[1]!, [unsaved, running]), { text: "50%", tone: "run" });
});
