// A segmentation belongs to the page it was started on: what other pages show, where its result and its errors go,
// what keeps the result out, and that nothing of it reaches another project.
import { CoreError } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { type DraftSave, draftsToSave, hasProjectDrafts, registerDraft, registerWork, wrapDraft } from "../../src/state/projectDrafts.ts";
import { gapEnds, gapKey, gapTag } from "../../src/workspaces/fill/model.ts";
import { applyQuestion, attachedTo, replaceQuestion } from "../../src/workspaces/arrange/attachedWork.ts";
import { SPLITS_JOB } from "../../src/workspaces/arrange/splits.ts";
import { CANCEL_JOB_FAILED, KEPT_CHANGING, STOPPED_WHILE_APPLYING, type SegmentSteps, type SegmentedProject, gainedWork, makesFor, notApplied, useSegmentRuns } from "../../src/workspaces/arrange/segmentRuns.ts";

const runs = () => useSegmentRuns.getState();
const run = (page: string) => runs().pages[page];
beforeEach(() => runs().reset());

type Gap = SegmentedProject["gaps"][number];
type Key = SegmentedProject["keys"][number];
type Item = SegmentedProject["timeline"][number];
type Cut = SegmentedProject["cuts"][number];
const step = (id: string, more: Partial<Cut["preprocess"][number]> = {}): Cut["preprocess"][number] =>
  ({ id, pluginId: "preprocess.any", settings: {}, enabled: true, output: null, runId: null, ...more });
const cut = (id: string, ...preprocess: Cut["preprocess"]): Cut => ({ id, preprocess });
const project = (more: Partial<SegmentedProject & { revision: number }> = {}): SegmentedProject & { revision: number } => ({
  revision: 1, pages: [{ id: "p1", splits: [{ cutId: "c1" }] }, { id: "p2", splits: [{ cutId: "c2" }] }],
  cuts: ["c0", "c1", "c2", "c3"].map((id) => cut(id)), gaps: [], keys: [], timeline: [], ...more,
});
const gap = (after: string, before: string, more: Partial<Gap> = {}): Gap => ({
  after, before, id: `${after}-${before}`, prompt: { text: "", by: null, negative: "" }, runs: [], chosen: [], parentId: null, leftKey: null,
  rightKey: null, children: [], intent: null, intentKeyIds: [], pairNote: null, gapClass: null, transition: null, clip: null, ...more,
});
const written = { prompt: { text: "she turns", by: null, negative: "" } };
const key = (id: string, more: Partial<Key> = {}): Key =>
  ({ id, kind: "output", source: `runs/r1/${id}.png`, runId: "r1", parentGapId: null, depth: 0, timeFrames: 4, ...more });
const item = (ref: string, more: Partial<Item> = {}): Item => ({
  ref, durationFrames: 12, motion: "static", transition: "cut", focus: null, timeFrames: 0, edited: [], kind: "image", fit: null, retime: null, ...more,
});
const tick = () => new Promise((resolve) => setImmediate(resolve));

/** A segmentation of `page` whose job ends when `finish` is called. */
function started(page: string, steps: Partial<SegmentSteps> = {}, before = project()) {
  let finish!: (job: { state: string; error?: string }) => void;
  const ended = new Promise<{ state: string; error?: string }>((resolve) => (finish = resolve));
  const applied: string[] = [];
  const over = runs().start(page, "segment.any", before, {
    project,
    check: async () => ({ ok: true, settings: {} }),
    submit: async () => `job of ${page}`,
    wait: async (id) => ({ id, ...(await ended) }),
    cancelJob: async () => undefined,
    apply: async (id) => void applied.push(id),
    jobs: async () => [],
    reread: () => assert.fail("read again"),
    ...steps,
  });
  return { applied, over, finish: async (job: { state: string; error?: string }) => { finish(job); await over; } };
}

test("only the page it was started on runs, until its result is applied", async () => {
  const { applied, finish } = started("p1");
  assert.equal(run("p1")?.running, "segment.any");
  assert.equal(run("p2"), undefined);
  await finish({ state: "succeeded" });
  assert.deepEqual(applied, ["job of p1"]);
  assert.deepEqual(run("p1"), { running: null, applying: false, error: null, issues: [] });
});

test("the page waits until its result is written, not only until the job ends", async () => {
  let written!: () => void;
  const { over, finish } = started("p1", { apply: () => new Promise<void>((resolve) => (written = resolve)) });
  void finish({ state: "succeeded" });
  await tick();
  assert.equal(run("p1")?.running, "segment.any");
  written();
  await over;
  assert.equal(run("p1")?.running, null);
});

test("two pages run beside each other; a second run of the same page does not start", { timeout: 5_000 }, async () => {
  const first = started("p1");
  const second = started("p2");
  const again = started("p1");
  await again.over;
  await second.finish({ state: "succeeded" });
  assert.deepEqual([run("p1")?.running, run("p2")?.running], ["segment.any", null]);
  await first.finish({ state: "succeeded" });
  assert.deepEqual([first.applied, second.applied, again.applied], [["job of p1"], ["job of p2"], []]);
});

for (const [what, steps, job, error] of [
  ["failed job", {}, { state: "failed", error: "out of memory" }, "out of memory"],
  ["cancelled job", {}, { state: "cancelled" }, "Segmentation cancelled"],
  ["refused job", { submit: () => Promise.reject(new Error("no such plugin")) }, { state: "succeeded" }, "no such plugin"],
  ["refused result", { apply: () => Promise.reject(new Error("no cut polygons")) }, { state: "succeeded" }, "no cut polygons"],
] as const) {
  test(`a ${what} shows at its own page only, and frees it`, async () => {
    const { applied, finish } = started("p1", steps);
    await finish(job);
    assert.deepEqual(run("p1"), { running: null, applying: false, error, issues: [] });
    assert.equal(run("p2"), undefined);
    assert.deepEqual(applied, []);
  });
}

test("refused settings are named at the page, and no job starts", async () => {
  const issues = [{ loc: ["size"], message: "too big", type: "value_error" }];
  await started("p1", { check: async () => ({ ok: false, issues }), submit: () => assert.fail("submitted") }).over;
  assert.deepEqual(run("p1"), { running: null, applying: false, error: null, issues });
});

test("how a run ended goes when it is dismissed or run again; one under way stays", async () => {
  await started("p1").finish({ state: "failed", error: "no" });
  runs().dismiss("p2");
  assert.equal(run("p1")?.error, "no");
  runs().dismiss("p1");
  assert.equal(run("p1")?.error, null);
  await started("p1").finish({ state: "failed", error: "no" });
  const { finish } = started("p1");
  assert.equal(run("p1")?.error, null);
  runs().dismiss("p1");
  assert.equal(run("p1")?.running, "segment.any");
  await finish({ state: "succeeded" });
});

for (const state of ["succeeded", "failed"]) {
  test(`another project shows nothing of a run that ${state} late, and it writes nothing`, async () => {
    let signal!: AbortSignal;
    const old = started("p1", { wait: async (id, given) => { signal = given; await tick(); return { id, state }; } });
    while (!signal) await tick();
    runs().reset();
    assert.deepEqual(runs().pages, {});
    assert.equal(signal.aborted, true, "it stops waiting for the job");
    const { finish } = started("p1"); // a page of the new project with the same ID
    await old.over;
    assert.deepEqual(old.applied, []);
    assert.deepEqual(run("p1"), { running: "segment.any", applying: false, error: null, issues: [] });
    await finish({ state: "succeeded" });
  });
}

test("a result that comes when the project is gone, before the page shows the next one, is not written", async () => {
  const { applied, finish } = started("p1", { project: () => null });
  await finish({ state: "succeeded" });
  assert.deepEqual(applied, []);
  assert.deepEqual(run("p1"), { running: null, applying: false, error: null, issues: [] });
});

/** Lets a segmentation of p1 end, started with `before` on screen; answers whether the result was written, and what the page says. */
async function outcome(steps: Partial<SegmentSteps>, before = project()) {
  const { applied, finish } = started("p1", { project: () => before, ...steps }, before);
  await finish({ state: "succeeded" });
  assert.equal(run("p1")?.running, null);
  return { written: applied.length > 0, says: run("p1")?.error };
}
const refused = (...found: string[]) => ({ written: false, says: notApplied(found) });
const JOB = "a job that has not finished";
const INPUT = "input that is not saved";
const done = { written: true, says: null };

test("a result does not take away work its cuts got since the click", async () => {
  const now = project({ gaps: [gap("c0", "c1", written)] });
  assert.deepEqual(await outcome({ project: () => now }), refused("gaps"));
  // Asked again with that work on screen, it is what the user agreed to replace.
  assert.deepEqual(await outcome({}, now), done);
});

const gains = (before: Partial<SegmentedProject>, more: Partial<SegmentedProject>) =>
  gainedWork("p1", project(before), project({ ...before, ...more })).length > 0;

test("new or changed gaps of the page's cuts count, what is gone or of another page does not", () => {
  const old = gap("c0", "c1", { runs: [{ plugin: "a@1", seed: 1, settings: {}, outputs: ["runs/r1/1.png"], elapsedSec: null }] });
  const before = { gaps: [old] };
  assert.equal(gains(before, {}), false);
  assert.equal(gains(before, { gaps: [old, gap("c1", "c2", written)] }), true, "a new gap");
  assert.equal(gains(before, { gaps: [{ ...old, runs: [...old.runs, ...old.runs] }] }), true, "a candidate in a gap named in the question");
  assert.equal(gains(before, { gaps: [] }), false, "less than was agreed to");
  assert.equal(gains(before, { gaps: [old, gap("c2", "c3", written)], timeline: [item("c2", { edited: ["motion"] })] }), false, "work of another page");
  // Another client can give the page a new cut meanwhile: its work was not in the question.
  assert.equal(gains(before, { pages: [{ id: "p1", splits: [{ cutId: "c9" }] }], gaps: [gap("c9", "c2", written)] }), true);
});

test("what the app makes by itself does not count: the class of a gap from a plugin, and a timeline nobody edited", () => {
  const made = { value: "cut", by: "prompt.any@1", runId: "r1" } as const;
  assert.equal(gains({}, { gaps: [gap("c0", "c1", { gapClass: made })] }), false, "a record made only for the class");
  assert.equal(gains({ gaps: [gap("c0", "c1", written)] }, { gaps: [gap("c0", "c1", { ...written, gapClass: made })] }), false, "a class for a gap with work");
  assert.equal(gains({}, { timeline: [item("c0"), item("c1", { timeFrames: 12 }), item("c2", { timeFrames: 24 })] }), false);
  const edited = item("c1", { edited: ["motion"], motion: "pan" });
  assert.equal(gains({ timeline: [edited] }, { timeline: [{ ...edited, timeFrames: 48, durationFrames: 9 }] }), false, "an edited item built anew");
  for (const field of ["intent", "transition", "pairNote"] as const) {
    const value = { intent: { description: "she turns" }, transition: "fade", pairNote: "ok" }[field];
    assert.equal(gains({}, { gaps: [gap("c0", "c1", { gapClass: made, [field]: value })] }), true, `${field} beside the class`);
  }
});

test("changes to work that was there at the click count: a class the user set, a key offset, timeline settings", () => {
  const child = (after: string, before: string, more: Partial<Gap> = {}) => gap(after, before, { parentId: "c0-c1", ...more });
  const split = gap("c0", "c1", {
    chosen: ["runs/r1/1.png"], children: [child("c0", "k1", { clip: { path: "runs/r2/clip.mp4" } as Gap["clip"] }), child("k1", "c1")],
  });
  const keys = [key("k1", { parentGapId: "c0-c1" }), key("k7", { parentGapId: "c2-c3" })];
  const refs = ["c1", "runs/r1/1.png", "runs/r1/k1.png", "runs/r2/clip.mp4"];
  const before = { gaps: [split], keys, timeline: [...refs, "c2"].map((ref) => item(ref)) };
  assert.equal(gains(before, {}), false);
  for (const value of ["cut", "same-shot"] as const) {
    assert.equal(gains(before, { gaps: [{ ...split, gapClass: { value, by: null, runId: null } }] }), true, "a class set by the user");
  }
  assert.equal(gains({}, { gaps: [gap("c0", "c1", { gapClass: { value: "cut", by: null, runId: null } })] }), true, "also as the first of the gap");
  assert.equal(gains(before, { keys: [{ ...keys[0]!, timeFrames: 6 }, keys[1]!] }), true, "an offset moved");
  assert.equal(gains(before, { keys: [keys[0]!, { ...keys[1]!, timeFrames: 6 }] }), false, "in a gap of another page");
  for (const ref of refs) {
    const length = (durationFrames: number) => before.timeline.map((one) => (one.ref === ref ? item(ref, { durationFrames, edited: ["durationFrames"] }) : one));
    assert.equal(gains(before, { timeline: length(24) }), true, `the length of ${ref}`);
    assert.equal(gains({ ...before, timeline: length(24) }, { timeline: length(30) }), true, `the length of ${ref}, set before too`);
  }
});

test("preprocessing steps of the page's cuts count when they are new or changed, and the page names them", async () => {
  const cuts = (...steps: Cut["preprocess"]) => [cut("c0"), cut("c1", ...steps), cut("c2")];
  const before = { cuts: cuts(step("s1")) };
  assert.deepEqual(await outcome({ project: () => project(before) }, project()), refused("preprocessing steps"));
  assert.deepEqual(await outcome({}, project(before)), done, "steps that were there at the click");
  for (const [what, steps] of Object.entries({
    "a setting": [step("s1", { settings: { radius: 3 } })], "turned off": [step("s1", { enabled: false })],
    "one more": [step("s1"), step("s2")], "its result": [step("s1", { output: "derived/c1.png", runId: "r1" })],
  })) assert.equal(gains(before, { cuts: cuts(...steps) }), true, what);
  assert.equal(gains(before, { cuts: cuts() }), false, "nothing is left that could be lost");
  assert.equal(gains({}, { cuts: [cut("c0"), cut("c1"), cut("c2", step("s1"))] }), false, "a cut of another page");
  const both = project({ ...before, gaps: [gap("c0", "c1", written)] });
  assert.deepEqual(await outcome({ project: () => both }, project()), refused("gaps", "preprocessing steps"));
  // Found only after the core refused the write.
  const late = changing([project(), project({ ...before, revision: 2 })]);
  assert.deepEqual(await outcome(late.steps), refused("preprocessing steps"));
  const job = (cutId: string, state: "queued" | "running" = "running") => ({ role: "preprocess" as const, state, tag: `preprocess ${cutId} (1/2)`, cutId });
  assert.deepEqual(await outcome({ jobs: async () => [job("c1")] }), refused(JOB));
  assert.deepEqual(await outcome({ jobs: async () => [job("c1", "queued")] }), refused(JOB));
  assert.deepEqual(await outcome({ jobs: async () => [job("c10")] }), done);
});

/** A project with these cuts in this order; the page's splits made a, b and c, in that order. */
const ordered = (order: string) => project({ pages: [{ id: "p1", splits: ["a", "b", "c"].map((cutId) => ({ cutId })) }], cuts: [...order].map((id) => cut(id)) });

test("a changed order of the page's cuts counts, one the splits gave does not", async () => {
  const reorders = (before: string, now: string) => gainedWork("p1", ordered(before), ordered(now)).length > 0;
  assert.deepEqual(await outcome({ project: () => ordered("xbacy") }, ordered("xabcy")), refused("the order of the cuts"));
  for (const [before, now, what] of [
    ["xabcy", "xacyb", "a cut of the page among other cuts"], ["xabcy", "axbcy", "another cut between them"],
    ["axbcy", "abxcy", "that cut moved on, after it was in the question"], ["bacx", "cbax", "another order than the one in the question"],
  ] as const) assert.equal(reorders(before, now), true, what);
  for (const [before, now, what] of [
    ["xabcy", "xyabc", "the whole page moved: the result goes there"], ["xabcy", "yxabcz", "the other cuts changed"],
    ["bacx", "abcx", "put back"], ["bacx", "bax", "a cut removed"], ["axybc", "axbc", "another cut removed"], ["axybc", "ayxbc", "other cuts between them keep their order"],
  ] as const) assert.equal(reorders(before, now), false, what);
});

test("the question names steps and a changed order, and is not asked without any work", () => {
  const ask = (order: string, more: Partial<SegmentedProject> = {}) => replaceQuestion(["a", "b", "c"], { ...ordered(order), ...more });
  const question = (count: number) =>
    `Re-segmenting this page will replace ${count} cut(s) that have gaps, keys, timeline items, preprocessing steps, or a changed order. Continue?`;
  assert.equal(ask("xabcy"), null);
  assert.equal(ask("yxabc"), null, "the page moved as a whole");
  assert.equal(ask("xbacy"), question(2));
  assert.equal(ask("xabcy", { cuts: [cut("x", step("s1")), cut("a"), cut("b", step("s1")), cut("c")] }), question(1), "only of the page's cuts");
  assert.equal(ask("xabcy", { gaps: [gap("a", "b")] }), question(2), "as before");
  assert.equal(replaceQuestion([], ordered("xy")), null);
});

test("applyQuestion covers steps on removed, kept, merged and cut splits, and grid vs editor order", () => {
  const saved = ["a", "b", "c"];
  const withCuts = (cuts: readonly Cut[], more: Partial<SegmentedProject> = {}) => ({ ...ordered("xabcy"), cuts, ...more });
  const job = (cutId: string, state: "queued" | "running" | "succeeded" | "failed" = "running") =>
    ({ role: "preprocess" as const, state, tag: `preprocess ${cutId} (1/2)`, cutId });

  // Nothing at risk: unchanged, or removing a cut without gaps, keys, timeline items or steps.
  assert.equal(applyQuestion(saved, ["a", "b", "c"], ordered("xabcy")), null);
  assert.equal(applyQuestion(saved, ["a", "c"], ordered("xabcy")), null);
  assert.equal(applyQuestion([], [], ordered("xy")), null);

  // Steps on a removed split (deleted): names only preprocessing steps.
  const bStepped = withCuts([cut("x"), cut("a"), cut("b", step("s1")), cut("c"), cut("y")]);
  assert.equal(
    applyQuestion(saved, ["a", "c"], bStepped),
    "Applying these splits will remove cut b along with preprocessing steps. Continue?",
  );

  // Unfinished preprocess job on a removed cut counts too; finished or another cut's job does not.
  assert.equal(
    applyQuestion(saved, ["a", "c"], ordered("xabcy"), [job("b", "running")]),
    "Applying these splits will remove cut b along with preprocessing steps. Continue?",
  );
  assert.equal(
    applyQuestion(saved, ["a", "c"], ordered("xabcy"), [job("b", "queued")]),
    "Applying these splits will remove cut b along with preprocessing steps. Continue?",
  );
  assert.equal(applyQuestion(saved, ["a", "c"], ordered("xabcy"), [job("b", "succeeded")]), null);
  assert.equal(applyQuestion(saved, ["a", "c"], ordered("xabcy"), [job("b", "failed")]), null);
  assert.equal(applyQuestion(saved, ["a", "c"], ordered("xabcy"), [job("b2", "running")]), null);

  // Removed cut with both a gap and steps: names both, and deduplicates the cut count.
  const bBoth = withCuts(bStepped.cuts, { gaps: [gap("a", "b")] });
  assert.equal(
    applyQuestion(saved, ["a", "c"], bBoth),
    "Applying these splits will remove cut b along with attached gaps, keys, or timeline items and preprocessing steps. Continue?",
  );
  // Two removed cuts: one has a gap, one has steps.
  const twoRemoved = withCuts([cut("x"), cut("a"), cut("b", step("s1")), cut("c"), cut("y")], { gaps: [gap("x", "a")] });
  assert.equal(
    applyQuestion(saved, ["c"], twoRemoved),
    "Applying these splits will remove 2 cuts along with attached gaps, keys, or timeline items and preprocessing steps. Continue?",
  );
  // Removed cut with only a gap: keeps the existing wording without naming steps or order.
  assert.equal(
    applyQuestion(saved, ["a", "c"], withCuts(ordered("xabcy").cuts, { gaps: [gap("a", "b")] })),
    "Applying these splits will remove cut b along with attached gaps, keys, or timeline items. Continue?",
  );

  // Steps on a kept split (moved/resized, or cut in two where the first half keeps the cutId): no question.
  assert.equal(applyQuestion(saved, ["a", "b", "c"], bStepped), null);
  assert.equal(applyQuestion(saved, ["a", "b", "c"], ordered("xabcy"), [job("b", "running")]), null);

  // Steps on a merged split: merge keeps the first split's cutId ("a") and drops the second ("b").
  const aStepped = withCuts([cut("x"), cut("a", step("s1")), cut("b"), cut("c"), cut("y")]);
  assert.equal(applyQuestion(saved, ["a", "c"], aStepped), null, "surviving cut keeps its steps");
  assert.equal(
    applyQuestion(saved, ["a", "c"], bStepped),
    "Applying these splits will remove cut b along with preprocessing steps. Continue?",
    "merged-away cut loses its steps",
  );

  // Order changed in the grid: asks about order only; moving the whole page together is not a loss.
  assert.equal(
    applyQuestion(saved, ["a", "b", "c"], ordered("xbacy")),
    "Applying these splits will change the order of the cuts. Continue?",
  );
  assert.equal(
    applyQuestion(saved, ["a", "b", "c"], ordered("axbcy")),
    "Applying these splits will change the order of the cuts. Continue?",
  );
  assert.equal(applyQuestion(saved, ["a", "b", "c"], ordered("xyabc")), null, "whole page moved together");

  // Removing the first old cut while another cut sits between page cuts moves the surviving page cuts ahead of it.
  const inter = project({
    pages: [{ id: "p1", splits: ["c10", "c11", "c12"].map((cutId) => ({ cutId })) }],
    cuts: ["c10", "c1", "c2", "c11", "c12"].map((id) => cut(id)),
  });
  assert.equal(
    applyQuestion(["c10", "c11", "c12"], ["c11", "c12"], inter),
    "Applying these splits will change the order of the cuts. Continue?",
  );
  // Removing the moved cut leaves the surviving cuts in the same order: no order question.
  const onlyRemovedMoved = project({
    pages: [{ id: "p1", splits: ["c10", "c11", "c12"].map((cutId) => ({ cutId })) }],
    cuts: ["c11", "c10", "c12"].map((id) => cut(id)),
  });
  assert.equal(applyQuestion(["c10", "c11", "c12"], ["c11", "c12"], onlyRemovedMoved), null);

  // Order changed on purpose in the editor (grid still in split order, or editor matches grid): no question.
  assert.equal(applyQuestion(saved, ["b", "a", "c"], ordered("xabcy")), null, "reordered in editor");
  assert.equal(applyQuestion(saved, ["b", "a", "c"], ordered("xbacy")), null, "editor order matches grid");

  // Both removed cut with steps and grid order changed: one question naming both.
  const gridAndSteps = {
    ...ordered("xbacy"),
    cuts: [cut("x"), cut("b"), cut("a"), cut("c", step("s1")), cut("y")],
  };
  assert.equal(
    applyQuestion(saved, ["a", "b"], gridAndSteps),
    "Applying these splits will remove cut c along with preprocessing steps, and change the order of the cuts. Continue?",
  );
});

test("a job that is not finished and makes something for a gap of the page counts as new work", async () => {
  const places = new Set(["c1", "k1"]);
  const job = (role: "generate" | "motion" | "upscale" | "prompt", state: "queued" | "running" | "succeeded", tag: string) => ({ role, state, tag, cutId: null });
  for (const role of ["generate", "motion", "upscale"] as const) {
    assert.equal(makesFor(places, [job(role, "queued", gapTag("c1", "c2"))]), true, role);
    assert.equal(makesFor(places, [job(role, "running", `${gapTag("c0", "k1")} · mask`)]), true, "in a split gap, with more in its tag");
  }
  assert.equal(makesFor(places, [job("generate", "succeeded", gapTag("c1", "c2"))]), false, "it is in the project already");
  assert.equal(makesFor(places, [job("prompt", "running", gapTag("c1", "c2"))]), false, "the class Fill asks for by itself");
  assert.equal(makesFor(places, [job("generate", "running", gapTag("c2", "c10"))]), false, "another page");
  assert.equal(makesFor(places, [job("generate", "running", "c1")]), false, "no gap");

  assert.deepEqual(await outcome({ jobs: async () => [job("generate", "running", gapTag("c0", "c1"))] }), refused(JOB));
  assert.deepEqual(await outcome({ jobs: async () => [job("generate", "running", gapTag("c2", "c3"))] }), done);
  const split = project({ gaps: [gap("c0", "c1")], keys: [key("k1", { parentGapId: "c0-c1" }), key("k2", { parentGapId: "c0-c1" })] });
  assert.deepEqual(await outcome({ jobs: async () => [job("generate", "running", gapTag("k1", "k2"))] }, split), refused(JOB), "between two keys of the gap");
});

test("a mask or a text that is not saved yet, on a gap of the page, counts as new work", async (t) => {
  let off = () => {};
  t.after(() => off());
  const typed = (about?: string[]) => {
    off();
    off = registerDraft(wrapDraft({ current: { label: "the mask (Regenerate)", content: [1], about } satisfies DraftSave }));
  };
  typed(gapEnds(gapKey("c0", "c1")));
  assert.deepEqual(await outcome({}), refused(INPUT));
  typed(["runs/r1/1.png"]);
  assert.deepEqual(await outcome({}, project({ gaps: [gap("c0", "c1", { chosen: ["runs/r1/1.png"] })] })), refused(INPUT), "a length of an image in the gap");
  typed(gapEnds(gapKey("c2", "c3")));
  assert.deepEqual(await outcome({}), done, "on a gap of another page");
  typed(); // the page splits, a message to the assistant
  assert.deepEqual(await outcome({}), done);
});

test("a prompt or steps a plugin is still making for a gap of the page count as new work, and no notice names them", async (t) => {
  let off = () => {};
  t.after(() => off());
  for (const restarts of [false, true]) {
    off = registerWork({ about: gapEnds(gapKey("c0", "c1")), restarts });
    assert.deepEqual(await outcome({}), refused(INPUT));
    assert.deepEqual(draftsToSave(), [], "nothing for Save and leaving to name");
    assert.equal(hasProjectDrafts(), !restarts, "the updater asks about a drafted prompt, as before, and not about steps");
    off();
    off = registerWork({ about: gapEnds(gapKey("c2", "c3")), restarts });
    assert.deepEqual(await outcome({}), done, "for a gap of another page");
    off();
  }
});

/** A core at `revisions[0]` that has a newer project at each write until the last one; the page reads it only when told to. */
function changing(versions: ReturnType<typeof project>[]) {
  const sent: number[] = [];
  let read = 0;
  return {
    sent,
    steps: {
      project: () => versions[read]!,
      apply: async (_id: string, revision: number) => {
        sent.push(revision);
        if (read < versions.length - 1) throw new CoreError("ProjectChangedError", "the project changed", 409);
      },
      reread: async () => void (read += 1),
    } satisfies Partial<SegmentSteps>,
  };
}

test("the result is written over the revision that was compared; a newer one is compared again", async () => {
  const other = changing([project({ revision: 3 }), project({ revision: 4, gaps: [gap("c2", "c3", written)] })]);
  assert.equal((await outcome(other.steps)).says, null);
  assert.deepEqual(other.sent, [3, 4], "work elsewhere does not hold it back");
  const own = changing([project({ revision: 3 }), project({ revision: 4, gaps: [gap("c0", "c1", written)] })]);
  assert.deepEqual(await outcome(own.steps), refused("gaps"));
  assert.deepEqual(own.sent, [3]);
});

test("a project that keeps changing ends the tries, and one that is left meanwhile says nothing", async () => {
  const busy = changing(Array.from({ length: 20 }, (_, revision) => project({ revision })));
  assert.deepEqual(await outcome(busy.steps), { written: false, says: KEPT_CHANGING }, "nothing says that there is new work");
  assert.deepEqual(busy.sent, [0, 1, 2, 3, 4]);
  let writes = 0;
  const unread = { apply: async () => { writes += 1; throw new CoreError("ProjectChangedError", "the project changed", 409); }, reread: async () => {} };
  assert.deepEqual(await outcome(unread), { written: false, says: KEPT_CHANGING }, "the newer project could not be read");
  assert.equal(writes, 5);
  let open = true;
  const { finish } = started("p1", {
    ...changing([project(), project()]).steps, project: () => (open ? project() : null), reread: async () => void (open = false),
  });
  await finish({ state: "succeeded" });
  assert.deepEqual(run("p1"), { running: null, applying: false, error: null, issues: [] });
});

test("another refusal is not tried again", async () => {
  let sent = 0;
  const saving = async () => { sent += 1; throw new CoreError("ProjectSavingError", "the project is being saved", 409); };
  assert.deepEqual(await outcome({ apply: saving }), { written: false, says: "the project is being saved" });
  assert.equal(sent, 1);
});

test("run.outputs on root and nested child gaps are tracked in places and timeline work", async (t) => {
  const child = gap("c0", "k1", {
    parentId: "c0-c1",
    runs: [{ plugin: "generate.any@1", seed: 1, settings: {}, outputs: ["runs/r2/child-out.png"], elapsedSec: null }],
  });
  const root = gap("c0", "c1", {
    runs: [{ plugin: "generate.any@1", seed: 1, settings: {}, outputs: ["runs/r1/root-out.png"], elapsedSec: null }],
    children: [child],
  });
  const other = gap("c2", "c3", {
    runs: [{ plugin: "generate.any@1", seed: 1, settings: {}, outputs: ["runs/r3/other-out.png"], elapsedSec: null }],
  });
  const base = project({
    gaps: [root, other],
    keys: [key("k1", { parentGapId: "c0-c1" })],
    timeline: [item("runs/r1/root-out.png"), item("runs/r2/child-out.png"), item("runs/r3/other-out.png")],
  });

  const { places } = attachedTo(["c1"], base);
  assert.equal(places.has("runs/r1/root-out.png"), true, "root run.outputs in places");
  assert.equal(places.has("runs/r2/child-out.png"), true, "nested child run.outputs in places");
  assert.equal(places.has("runs/r3/other-out.png"), false, "another page's run.outputs excluded");

  // An edited timeline item on either root or nested run.outputs counts as gained timeline work.
  for (const ref of ["runs/r1/root-out.png", "runs/r2/child-out.png"]) {
    const edited = base.timeline.map((one) => (one.ref === ref ? item(ref, { durationFrames: 24, edited: ["durationFrames"] }) : one));
    assert.deepEqual(gainedWork("p1", base, { ...base, timeline: edited }), ["timeline items"], ref);
  }
  const editedOther = base.timeline.map((one) =>
    one.ref === "runs/r3/other-out.png" ? item(one.ref, { durationFrames: 24, edited: ["durationFrames"] }) : one,
  );
  assert.deepEqual(gainedWork("p1", base, { ...base, timeline: editedOther }), [], "other page's output ignored");

  // An unsaved draft targeting a root or nested run.outputs blocks segmentation.
  let off = () => {};
  t.after(() => off());
  for (const ref of ["runs/r1/root-out.png", "runs/r2/child-out.png"]) {
    off();
    off = registerDraft(wrapDraft({ current: { label: "timeline item", content: [24], about: [ref] } satisfies DraftSave }));
    assert.deepEqual(await outcome({}, base), refused(INPUT), ref);
  }
});

test("a result the core refuses for a job that started just before is kept out in the words of one found in time", async () => {
  const { finish } = started("p1", { apply: () => Promise.reject(new CoreError(SPLITS_JOB, "the core's words", 409)) });
  await finish({ state: "succeeded" });
  assert.deepEqual(run("p1"), { running: null, applying: false, error: notApplied(["a job that has not finished"]), issues: [] });
});

test("only a result kept out by a job says to deal with that job before another run", () => {
  assert.equal(
    notApplied([JOB]),
    "Not applied: a job for cuts of this page has not finished. Wait for the job, resume the queue if it is paused, or cancel the job; then segment the page again.",
  );
  assert.doesNotMatch(notApplied([JOB]), /added/);
  assert.equal(
    notApplied(["gaps", JOB]),
    "Not applied: a job for cuts of this page has not finished, and work was added while the segmentation ran (gaps). Wait for the job, resume the queue if it is paused, or cancel the job; then segment the page again to replace them.",
  );
  assert.match(notApplied(["gaps"]), /\. Run it again to replace them\.$/);
});

for (const stepName of ["check", "submit", "jobs", "reread"] as const) {
  test(`cancelling frees a page stuck on an unanswered ${stepName} request, and a late answer does no harm`, async () => {
    let resolveLate!: () => void;
    let submitted = 0;
    const cancelledJobs: string[] = [];
    const applied: string[] = [];
    const hang = () => new Promise<never>((resolve) => {
      resolveLate = () => resolve(undefined as never);
    });
    const steps: SegmentSteps = {
      project,
      check: async () => (stepName === "check" ? (await hang(), { ok: true as const, settings: {} }) : { ok: true as const, settings: {} }),
      submit: async () => {
        if (stepName === "submit") await hang();
        submitted += 1;
        return `job-${submitted}`;
      },
      wait: async (id) => ({ id, state: "succeeded" }),
      cancelJob: async (id) => void cancelledJobs.push(id),
      jobs: async () => (stepName === "jobs" ? (await hang(), []) : []),
      apply: async (id) => {
        if (stepName === "reread") throw new CoreError("ProjectChangedError", "changed", 409);
        applied.push(id);
      },
      reread: async () => {
        if (stepName === "reread") await hang();
      },
    };
    const first = runs().start("p1", "segment.any", project(), steps);
    while (!resolveLate) await tick();
    assert.equal(run("p1")?.running, "segment.any");
    assert.equal(run("p1")?.applying, false);

    runs().cancel("p1");
    assert.deepEqual(run("p1"), { running: null, applying: false, error: null, issues: [] });

    // A second run can start right away; the late answer to the first must not clobber it or write.
    const second = started("p1");
    assert.equal(run("p1")?.running, "segment.any");
    resolveLate();
    await first;
    await tick();
    assert.equal(run("p1")?.running, "segment.any", "the late answer did not clear the second run");
    assert.deepEqual(applied, [], "the cancelled run never applied");
    if (stepName === "check") assert.equal(submitted, 0, "the cancelled check never submitted");
    if (stepName === "submit") assert.deepEqual(cancelledJobs, ["job-1"], "late submit id is cancelled");
    else assert.deepEqual(cancelledJobs, [], "already-finished or unsubmitted job is not cancelled");
    await second.finish({ state: "succeeded" });
    assert.deepEqual(second.applied, ["job of p1"]);
  });
}

test("cancelling while waiting for the job cancels it in the core, and reports when that fails", async () => {
  const cancelledJobs: string[] = [];
  const first = started("p1", { cancelJob: async (id) => void cancelledJobs.push(id) });
  await tick();
  runs().cancel("p1");
  await tick();
  assert.deepEqual(cancelledJobs, ["job of p1"]);
  assert.deepEqual(run("p1"), { running: null, applying: false, error: null, issues: [] });
  await first.finish({ state: "cancelled" });

  // When POST /jobs/{id}/cancel fails, the page says the job goes on in Jobs.
  const second = started("p1", { cancelJob: () => Promise.reject(new Error("offline")) });
  await tick();
  runs().cancel("p1");
  await tick();
  assert.deepEqual(run("p1"), { running: null, applying: false, error: CANCEL_JOB_FAILED, issues: [] });
  await second.finish({ state: "succeeded" });
  assert.deepEqual(second.applied, []);
});

test("once apply is sent, Stop waiting rereads the project and warns that splits may still be written", async () => {
  let resolveApply!: () => void;
  let rereads = 0;
  const cancelledJobs: string[] = [];
  const first = started("p1", {
    cancelJob: async (id) => void cancelledJobs.push(id),
    apply: () => new Promise<void>((resolve) => (resolveApply = resolve)),
    reread: async () => void (rereads += 1),
  });
  void first.finish({ state: "succeeded" });
  while (!resolveApply) await tick();
  assert.equal(run("p1")?.applying, true);

  runs().cancel("p1");
  await tick();
  assert.deepEqual(run("p1"), { running: null, applying: false, error: STOPPED_WHILE_APPLYING, issues: [] });
  assert.equal(rereads, 1);
  assert.deepEqual(cancelledJobs, [], "finished job is not cancelled");

  // Late apply answer does not clobber the warning or a newer run.
  resolveApply();
  await first.over;
  assert.deepEqual(run("p1"), { running: null, applying: false, error: STOPPED_WHILE_APPLYING, issues: [] });
});
