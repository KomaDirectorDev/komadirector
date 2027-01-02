/**
 * Pure domain helpers for the Fill workspace, kept free of React/DOM so they
 * can be unit-tested in Node.
 */
import type { CoreEvent, Schema } from "@komadirector/core-client";
import type { Job } from "../../jobs/model.ts";
import type { Plugin } from "../../plugins/model.ts";

export type ProjectView = Schema<"ProjectView">;
export type Cut = Schema<"Cut">;
export type Gap = Schema<"Gap">;
export type ImageSource = { kind: "cut"; cutId: string; derived?: boolean } | { kind: "file"; relPath: string };
export type Key = Schema<"Key">;
type PositionedKey = Key & { frameInGap: number };

export interface IntentDraft {
  description: string;
  camera: string;
  keep: string;
  avoid: string;
  steps: { text: string; at: number; keyId: string | null }[];
}

export interface GapEndpoint {
  id: string;
  kind: "cut" | "key";
  name: string | null;
  /** Project-relative image path for plugin inputs (derived cut when present, else original cut or key source). */
  imagePath: string;
  /** Image source for UI thumbnails and previews. */
  imageSource: ImageSource;
}

export interface GapPair {
  key: string;
  /** Index of the owning root gap (between `cuts[index]` and `cuts[index + 1]`). */
  index: number;
  /** Tree nesting depth: 0 for root gaps between adjacent cuts, 1+ for child gaps created by keys. */
  depth: number;
  after: GapEndpoint;
  before: GapEndpoint;
  gap: Gap | null;
}

function findRootAndPath(
  gaps: readonly Gap[],
  after: string,
  before: string,
): { root: Gap; path: { parent: Gap; side: "left" | "right" }[] } | null {
  const walk = (
    gap: Gap,
    path: { parent: Gap; side: "left" | "right" }[],
  ): { parent: Gap; side: "left" | "right" }[] | null => {
    if (gap.after === after && gap.before === before) return path;
    if (gap.children.length !== 2) return null;
    const [left, right] = gap.children as [Gap, Gap];
    return walk(left, [...path, { parent: gap, side: "left" }])
      ?? walk(right, [...path, { parent: gap, side: "right" }]);
  };
  for (const root of gaps) {
    const path = walk(root, []);
    if (path !== null) return { root, path };
  }
  return null;
}

/** Frames come from the saved timeline or an explicitly positioned key. */
export function gapPositions(project: ProjectView["project"], pair: GapPair) {
  const keysByParent = new Map<string, Key[]>();
  for (const key of project.keys) {
    if (key.parentGapId === null) continue;
    const siblings = keysByParent.get(key.parentGapId) ?? [];
    siblings.push(key);
    keysByParent.set(key.parentGapId, siblings);
  }
  const keys: PositionedKey[] = [];
  const endpointFrames = new Map([[pair.after.id, 0]]);
  const walk = (gap: Gap) => {
    const startOffset = endpointFrames.get(gap.after) ?? 0;
    const splitKeys = (gap.id ? keysByParent.get(gap.id) : undefined) ?? [];
    if (gap.children.length === 2 && splitKeys.length === 1) {
      const [left, right] = gap.children as [Gap, Gap];
      const key = splitKeys[0]!;
      const frameInGap = startOffset + key.timeFrames;
      endpointFrames.set(key.id, frameInGap);
      walk(left);
      keys.push({ ...key, frameInGap });
      walk(right);
      return;
    }
    for (const key of splitKeys) {
      const frameInGap = startOffset + key.timeFrames;
      endpointFrames.set(key.id, frameInGap);
      keys.push({ ...key, frameInGap });
    }
    for (const child of gap.children) walk(child);
  };
  if (pair.gap) walk(pair.gap);
  const cutItems = new Map<string, (typeof project.timeline)[number]>();
  const cutIds = project.cuts.map((cut) => cut.id);
  let cutPos = 0;
  for (const item of project.timeline) {
    if (cutPos < cutIds.length && item.ref === cutIds[cutPos]) {
      cutItems.set(cutIds[cutPos]!, item);
      cutPos += 1;
    }
  }
  // A root gap runs from the end of its left cut to the start of its right cut (docs/plan.md §7).
  const located = findRootAndPath(project.gaps, pair.after.id, pair.before.id);
  const rootAfter = located ? located.root.after : pair.after.id;
  const rootBefore = located ? located.root.before : pair.before.id;
  const afterItem = cutItems.get(rootAfter);
  const beforeItem = cutItems.get(rootBefore);
  let start = afterItem
    ? afterItem.timeFrames + afterItem.durationFrames
    : project.keys.find((key) => key.source === rootAfter)?.timeFrames;
  let end = beforeItem
    ? beforeItem.timeFrames
    : project.keys.find((key) => key.source === rootBefore)?.timeFrames;
  let span: number | undefined = start !== undefined && end !== undefined && end > start ? end - start : undefined;
  if (located && located.path.length > 0) {
    const keysById = new Map(project.keys.map((key) => [key.id, key]));
    for (const { parent, side } of located.path) {
      const splitKeyId = parent.children[0]?.before;
      const key = splitKeyId ? keysById.get(splitKeyId) : undefined;
      if (!key || key.timeFrames <= 0) {
        start = undefined;
        end = undefined;
        span = undefined;
        break;
      }
      if (side === "left") {
        if (start !== undefined) end = start + key.timeFrames;
        span = key.timeFrames;
      } else {
        if (start !== undefined) start += key.timeFrames;
        span = span !== undefined ? span - key.timeFrames : undefined;
      }
    }
    if (span !== undefined && span <= 0) span = undefined;
  }
  return { keys, start, end, span, fps: project.settings.fps };
}

/** Whether Make key can take `frame`: a whole frame inside the gap, or any from 1 on while its length is not known. */
export function isKeyFrame(frame: number, span: number | undefined): boolean {
  return Number.isSafeInteger(frame) && frame > 0 && (span === undefined || frame < span);
}

/**
 * The line beside Make key's frame field: what is missing, how long the gap is, or what the frame does to a gap
 * whose length is not known (the core then makes room for the key when it builds the timeline). A known length is
 * only promised where the core surely keeps it: in a gap between two cuts with enough frames for its images. Inside
 * a split gap that also depends on the images around it, so the line says when the length can change.
 *
 * @param view - The project shown.
 * @param pair - The gap that the key splits.
 * @param span - The gap's length in frames (`gapPositions`), undefined when it is not known.
 * @param path - The chosen image that becomes the key.
 * @param frame - The typed frame; 0 when the field is empty.
 */
export function keyFrameHint(
  { project, timelineOutOfDate }: Pick<ProjectView, "project" | "timelineOutOfDate">,
  pair: GapPair,
  span: number | undefined,
  path: string,
  frame: number,
): string {
  const typed = isKeyFrame(frame, span);
  const range = span === undefined ? "Type the frame where the key starts, 1 or more."
    : span < 2 ? "The gap is too short for a key." : `Type a frame from 1 to ${span - 1}.`;
  const ask = typed ? "" : `${range} `;
  // First: whatever the saved timeline says, the gap plays only its transition once it is built again.
  const root = findRootAndPath(project.gaps, pair.after.id, pair.before.id)?.root;
  if (root?.transition) return `${ask}The timeline plays a ${root.transition} transition here; the key is kept but not played.`;
  if (span !== undefined) {
    const length = `The gap is ${span} ${span === 1 ? "frame" : "frames"} long`;
    if (span < 2) return `${length}, too short for a key.`;
    if (!typed) return `${length}: type a frame from 1 to ${span - 1}.`;
    // The core gives up the saved length when images have no frame of their own; how long the gap is then, only it knows.
    const chosen = pair.gap?.chosen ?? [];
    const before = chosen.indexOf(path);
    if (pair.depth === 0 && frame >= before && span - frame >= chosen.length - before) return `${length}.`;
    return `${length} now. It can get longer when one side of a key has more images than frames${pair.depth === 0 ? ", as here" : ""}.`;
  }
  if (!typed) {
    const how = project.timeline.length === 0
      ? " yet: open Timeline to set it."
      : timelineOutOfDate ? " yet: rebuild the timeline to set it." : ".";
    return `${ask}The length of the gap is not known${how}`;
  }
  const length = `${frame} ${frame === 1 ? "frame" : "frames"} (${(frame / project.settings.fps).toFixed(1)} s)`;
  // With nothing before the key but the cut, all of it is new. Otherwise the images before it share these frames.
  return pair.depth === 0 && !pair.gap?.clip && pair.gap?.chosen[0] === path
    ? `This makes the gap ${length} longer: ${pair.after.id} is held until the key.`
    : `This makes the gap more than ${length} long.`;
}

export type GapPositions = ReturnType<typeof gapPositions>;

export function keyFraction(key: PositionedKey, { span }: GapPositions): number | undefined {
  if (span === undefined || span <= 0) return undefined;
  if (key.frameInGap > span) return undefined;
  return key.frameInGap / span;
}

/**
 * Where an accepted key may move (docs/plan.md §7 rule 3). Offsets (`min`, `max`, `timeFrames`)
 * are frames from the start of the key's parent gap; `parentStart` is that start in frames from the
 * root gap's start. The left neighbour is the last key of the left child gap (or the parent's start).
 * Keys in the right child gap are relative to this key, so they move with it (`carried`); the move stops
 * when the farthest of them reaches the parent's end. `max` is undefined when the parent's end is not
 * known (no timeline yet). The core still checks the leaf gaps' item counts and may refuse a move.
 */
export interface KeyMoveRange {
  keyId: string;
  timeFrames: number;
  parentStart: number;
  min: number;
  max: number | undefined;
  carried: string[];
}

function findGapPath(
  gap: Gap | null,
  targetId: string | null,
  path: { parent: Gap; side: "left" | "right" }[] = [],
): { gap: Gap; path: { parent: Gap; side: "left" | "right" }[] } | undefined {
  if (!gap || targetId === null) return undefined;
  if (gap.id === targetId) return { gap, path };
  if (gap.children.length === 2) {
    const [left, right] = gap.children as [Gap, Gap];
    return findGapPath(left, targetId, [...path, { parent: gap, side: "left" }])
      ?? findGapPath(right, targetId, [...path, { parent: gap, side: "right" }]);
  }
  for (const child of gap.children) {
    const found = findGapPath(child, targetId, path);
    if (found) return found;
  }
  return undefined;
}

function subtreeGapIds(gap: Gap | undefined, into = new Set<string>()): Set<string> {
  if (!gap) return into;
  if (gap.id) into.add(gap.id);
  for (const child of gap.children) subtreeGapIds(child, into);
  return into;
}

function minSubtreeFrames(gap: Gap | undefined, keysByParent: ReadonlyMap<string, PositionedKey>): number {
  if (!gap || !gap.id) return 1;
  const key = keysByParent.get(gap.id);
  if (!key) return 1;
  const left = gap.children.find((child) => child.before === key.id);
  const right = gap.children.find((child) => child.after === key.id);
  const leftMin = minSubtreeFrames(left, keysByParent);
  const rightMin = minSubtreeFrames(right, keysByParent);
  return key.timeFrames > 0 ? Math.max(key.timeFrames, leftMin) + rightMin : leftMin + rightMin;
}

/**
 * Compute the valid offset range for moving `keyId` inside its parent gap, accounting for nested
 * keys (both timed and unset) so the strip agrees with the core's `validate_gap_keys`.
 *
 * @param pair - Viewed gap pair owning the strip.
 * @param positions - Resolved key positions and span for `pair`.
 * @param keyId - Identifier of the key to inspect.
 * @returns Move range and carried descendant key IDs, or undefined if `keyId` is not in `pair`.
 */
export function keyMoveRange(pair: GapPair, positions: GapPositions, keyId: string): KeyMoveRange | undefined {
  const key = positions.keys.find((item) => item.id === keyId);
  const located = findGapPath(pair.gap, key?.parentGapId ?? null);
  if (!key || !located) return undefined;
  const { gap: parent, path } = located;
  const keysByParent = new Map<string, PositionedKey>();
  for (const item of positions.keys) {
    if (item.parentGapId !== null) keysByParent.set(item.parentGapId, item);
  }
  const frameOf = (id: string) =>
    id === pair.after.id ? 0 : id === pair.before.id ? positions.span : positions.keys.find((item) => item.id === id)?.frameInGap;
  const parentStart = frameOf(parent.after) ?? 0;
  let parentSpan: number | undefined = positions.span;
  for (const { parent: anc, side } of path) {
    const ancKey = anc.id ? keysByParent.get(anc.id) : undefined;
    if (!ancKey) {
      parentSpan = undefined;
      break;
    }
    if (side === "left") {
      if (ancKey.timeFrames > 0) {
        parentSpan = ancKey.timeFrames;
      } else {
        const rightSibling = anc.children.find((child) => child.after === ancKey.id);
        parentSpan = parentSpan === undefined ? undefined : parentSpan - minSubtreeFrames(rightSibling, keysByParent);
      }
    } else if (ancKey.timeFrames > 0) {
      parentSpan = parentSpan === undefined ? undefined : parentSpan - ancKey.timeFrames;
    } else {
      const leftSibling = anc.children.find((child) => child.before === ancKey.id);
      parentSpan = parentSpan === undefined ? undefined : parentSpan - minSubtreeFrames(leftSibling, keysByParent);
    }
  }
  const leftChild = parent.children.find((child) => child.before === key.id);
  const rightChild = parent.children.find((child) => child.after === key.id);
  const rightIds = subtreeGapIds(rightChild);
  const carried = positions.keys.filter((item) => item.parentGapId !== null && rightIds.has(item.parentGapId)).map((item) => item.id);
  return {
    keyId,
    timeFrames: key.timeFrames,
    parentStart,
    min: minSubtreeFrames(leftChild, keysByParent),
    max: parentSpan === undefined ? undefined : parentSpan - minSubtreeFrames(rightChild, keysByParent),
    carried,
  };
}

/** Clamp a wanted offset into the key's range: the drag stops at the neighbours (rule 3). */
export function clampKeyTime(range: KeyMoveRange, wanted: number): number {
  const upper = range.max ?? Number.POSITIVE_INFINITY;
  return Math.max(range.min, Math.min(upper, Math.round(wanted)));
}

/** Frames from the root gap's start of every key while `range`'s key sits at offset `timeFrames`. */
export function movedKeyFrames(positions: GapPositions, range: KeyMoveRange, timeFrames: number): Map<string, number> {
  const delta = timeFrames - range.timeFrames;
  const moved = new Set([range.keyId, ...range.carried]);
  return new Map(positions.keys.map((key) => [key.id, key.frameInGap + (moved.has(key.id) ? delta : 0)]));
}

export function generationTiming(draft: IntentDraft, { keys, start, end, fps }: GapPositions) {
  const first = draft.steps.find((step) => step.text.trim());
  const linked = keys.find((key) => key.id === first?.keyId);
  if (start === undefined) return undefined;
  const offset = linked?.frameInGap ?? (end !== undefined && end > start ? (end - start) * (first?.at ?? 0.5) : undefined);
  if (offset === undefined) return undefined;
  return {
    time_sec: (start + offset) / fps,
    prev_time_sec: start / fps,
    next_time_sec: end === undefined ? null : end / fps,
  };
}

export function readIntent(gap: Gap | null): IntentDraft {
  const intent = gap?.intent;
  return {
    description: intent?.description ?? "",
    camera: intent?.camera ?? "",
    keep: intent?.keep?.join("\n") ?? "",
    avoid: intent?.avoid?.join("\n") ?? "",
    steps: (intent?.steps ?? []).map((step, i) => ({ ...step, keyId: gap?.intentKeyIds[i] ?? null })),
  };
}

export function writeIntent(draft: IntentDraft, positions: GapPositions) {
  const lines = (value: string) => value.split("\n").map((line) => line.trim()).filter(Boolean);
  const steps = draft.steps.filter((step) => step.text.trim()).map((step) => {
    const key = positions.keys.find((item) => item.id === step.keyId);
    return { text: step.text.trim(), at: (key && keyFraction(key, positions)) ?? step.at, keyId: key?.id ?? null };
  });
  return {
    intent: {
      description: draft.description.trim(),
      camera: draft.camera.trim(),
      keep: lines(draft.keep),
      avoid: lines(draft.avoid),
      steps: steps.map(({ at, text }) => ({ at, text })),
    },
    keyIds: steps.map(({ keyId }) => keyId),
  };
}

/** What a generation gets beside the gap: the texts, and what the page knows of the plugin. */
export interface GenerationChoice {
  prompt: string;
  negative: string;
  /** How many stills a generate plugin makes, as typed; it is held between 1 and 16. */
  count: number;
  role: Plugin["role"] | undefined;
  /** The plugin has the capability `intent`. One that has not gets the intent's text at the end of the prompt. */
  usesIntent: boolean;
}

/**
 * The input of a generate or motion job for `target`, with its intent as `draft` holds it. The assistant's
 * `generate_candidates` follows the same rule for what is saved (`core/src/komadirector/project/generation.py`). One table,
 * `core/tests/fixtures/generation-input.json`, tests both: change the rule there first, then here and in the core.
 */
export function generationInput(project: ProjectView["project"], target: GapPair, draft: IntentDraft, { prompt, negative, count, role, usesIntent }: GenerationChoice) {
  const positions = gapPositions(project, target);
  const { intent } = writeIntent(draft, positions);
  const timing = generationTiming(draft, positions);
  const authorText = [
    intent.description,
    ...intent.steps.map((step) => `At ${Math.round(step.at * 100)}%: ${step.text}`),
    intent.camera && `Camera: ${intent.camera}`,
    intent.keep.length > 0 && `Keep: ${intent.keep.join(", ")}`,
    intent.avoid.length > 0 && `Avoid: ${intent.avoid.join(", ")}`,
  ].filter(Boolean).join("\n");
  const common = {
    cut_a: target.after.imagePath,
    cut_b: target.before.imagePath,
    intent: authorText ? intent : null,
    ...(timing && { timing }),
    prompt: usesIntent ? prompt : [prompt, authorText].filter(Boolean).join("\n"),
    negative_prompt: negative,
  };
  // A motion engine makes one clip from A to B; a generate engine makes `count` stills.
  return role === "motion"
    ? { ...common, fps: project.settings.fps }
    : { ...common, count: Math.min(16, Math.max(1, Math.round(count) || 1)) };
}

export function proposedSteps(value: unknown): Schema<"IntentStep">[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((step) => {
    if (typeof step?.text !== "string" || !step.text.trim() ||
        typeof step.at !== "number" || !Number.isFinite(step.at) || step.at < 0 || step.at > 1) return [];
    return [{ text: step.text.trim(), at: step.at }];
  });
}

export interface StagingCandidate {
  path: string;
  plugin: string;
  seed: number | null;
  elapsedSec: number | null;
  runIndex: number;
}

/** An evaluate plugin's latest verdict on one candidate (FR-13), read from run records by the core. */
export type CandidateEvaluation = Schema<"CandidateEvaluation">;

/** Staging tray order: as generated (newest run first) or best score first. */
export type CandidateSort = "generated" | "score";

/** UI key for an adjacent cut pair (used for active selection and batch checkboxes). */
export const gapKey = (after: string, before: string): string => `${after}->${before}`;

/** The two ends of the gap `key` stands for: cut IDs, or key IDs inside a split gap. */
export const gapEnds = (key: string): string[] => key.split("->");

/** Job tag shared between the core's gap jobs and the Fill UI. */
export const gapTag = (after: string, before: string): string => `gap ${after}→${before}`;

/** The two ends of the gap that a job's tag names (`gapTag`, also with more after it); none for another job. */
export const taggedGapEnds = (tag: string): string[] => /^gap (\S+)→(\S+)/.exec(tag)?.slice(1) ?? [];

/** Finds an existing gap record for `(after, before)`, if any. */
export function findGap(gaps: readonly Gap[], after: string, before: string): Gap | null {
  return gaps.find((g) => g.after === after && g.before === before) ?? null;
}

/** Resolves a cut or key id to a gap endpoint with its image path and UI image source. */
export function resolveGapEndpoint(
  id: string,
  cutsById: ReadonlyMap<string, Cut>,
  keysById: ReadonlyMap<string, Key>,
): GapEndpoint | null {
  const cut = cutsById.get(id);
  if (cut) {
    return {
      id: cut.id,
      kind: "cut",
      name: cut.name,
      imagePath: cut.derived ?? cut.src,
      imageSource: { kind: "cut", cutId: cut.id, derived: cut.derived !== null },
    };
  }
  const key = keysById.get(id);
  if (!key) return null;
  if (key.kind === "cut") {
    const sourceCut = cutsById.get(key.source);
    if (sourceCut) {
      return {
        id: key.id,
        kind: "key",
        name: null,
        imagePath: sourceCut.derived ?? sourceCut.src,
        imageSource: { kind: "cut", cutId: sourceCut.id, derived: sourceCut.derived !== null },
      };
    }
  }
  return {
    id: key.id,
    kind: "key",
    name: null,
    imagePath: key.source,
    imageSource: { kind: "file", relPath: key.source },
  };
}

/** Active root gaps (adjacent cut pairs) and their nested child gaps in depth-first tree order. */
export function activeGapList(view: {
  project: { cuts: readonly Cut[]; gaps: readonly Gap[]; keys?: readonly Key[] };
}): GapPair[] {
  const byPair = new Map<string, Gap>();
  for (const gap of view.project.gaps) {
    byPair.set(gapKey(gap.after, gap.before), gap);
  }
  const cuts = view.project.cuts;
  const cutsById = new Map(cuts.map((cut) => [cut.id, cut]));
  const keysById = new Map((view.project.keys ?? []).map((key) => [key.id, key]));
  const pairs: GapPair[] = [];

  const appendChildren = (parent: Gap, index: number, depth: number) => {
    for (const child of parent.children) {
      const after = resolveGapEndpoint(child.after, cutsById, keysById);
      const before = resolveGapEndpoint(child.before, cutsById, keysById);
      if (!after || !before) continue;
      pairs.push({
        key: gapKey(child.after, child.before),
        index,
        depth,
        after,
        before,
        gap: child,
      });
      appendChildren(child, index, depth + 1);
    }
  };

  for (let i = 0; i + 1 < cuts.length; i++) {
    const after = resolveGapEndpoint(cuts[i]!.id, cutsById, keysById)!;
    const before = resolveGapEndpoint(cuts[i + 1]!.id, cutsById, keysById)!;
    const key = gapKey(after.id, before.id);
    const gap = byPair.get(key) ?? null;
    pairs.push({ key, index: i, depth: 0, after, before, gap });
    if (gap) appendChildren(gap, i, 1);
  }
  return pairs;
}

/** Resolves the currently selected gap, falling back to the first active gap when missing or inactive. */
export function resolveActiveGap(gaps: readonly GapPair[], current: readonly [string, string] | null): GapPair | null {
  if (gaps.length === 0) return null;
  if (current) {
    const match = gaps.find((g) => g.after.id === current[0] && g.before.id === current[1]);
    if (match) return match;
  }
  return gaps[0] ?? null;
}

/** The gap Fill shows, and what it was shown for. */
export interface ShownGap {
  opening: string;
  /** The gap chosen last when it was shown, if any: the same array as `activeGap`, so choosing again is a new choice. */
  choice: readonly [string, string] | null;
  gap: readonly [string, string];
}

/**
 * The gap Fill shows: the one on screen (`shown`) while it exists and nothing else was chosen, also when it was not
 * chosen itself, so a cut put in front of it does not take it away from the user. Else as `resolveActiveGap`.
 */
export function resolveShownGap(
  gaps: readonly GapPair[], choice: readonly [string, string] | null, shown: ShownGap | null, opening: string,
): GapPair | null {
  const kept = shown && shown.opening === opening && shown.choice === choice
    ? gaps.find((g) => g.after.id === shown.gap[0] && g.before.id === shown.gap[1])
    : undefined;
  return kept ?? resolveActiveGap(gaps, choice);
}

/** The project's record of a gap by its key, also of one that is not shown because its cuts are no longer neighbours. */
export function gapRecord(records: readonly Gap[], key: string): Gap | null {
  for (const record of records) {
    const found = gapKey(record.after, record.before) === key ? record : gapRecord(record.children, key);
    if (found) return found;
  }
  return null;
}

/** Where Arrange's "Fill gaps →" lands: the first gap with nothing chosen, else the first gap. */
export function firstUnfilledGap(gaps: readonly GapPair[]): GapPair | null {
  return gaps.find((g) => (g.gap?.chosen.length ?? 0) === 0) ?? gaps[0] ?? null;
}

/** Flattens a gap's runs into staging candidates (newest run first, deduplicated by relative output path). */
export function stagingCandidates(gap: Gap | null): StagingCandidate[] {
  if (!gap) return [];
  const seen = new Set<string>();
  const candidates: StagingCandidate[] = [];
  for (let r = gap.runs.length - 1; r >= 0; r--) {
    const run = gap.runs[r]!;
    if (isClipRun(run)) continue; // clips are listed by the clip panel, not as still candidates
    for (const path of run.outputs) {
      if (seen.has(path)) continue;
      seen.add(path);
      candidates.push({
        path,
        plugin: run.plugin,
        seed: run.seed,
        elapsedSec: run.elapsedSec,
        runIndex: r,
      });
    }
  }
  return candidates;
}

/**
 * A candidate made by a motion plugin (a clip). `stagingCandidates` leaves clips out (the clip panel lists
 * them); this guards candidates built elsewhere.
 */
export const isClipCandidate = (candidate: StagingCandidate): boolean => isClipRun(candidate);

/** Jobs belonging to `(after, before)` via the shared gap tag. */
export function gapJobs(jobs: readonly Job[], after: string, before: string): Job[] {
  const tag = gapTag(after, before);
  return jobs.filter((job) => job.tag === tag);
}

/** Most recently submitted job in `jobs`, optionally filtered by plugin role. */
export function latestJob(jobs: readonly Job[], role?: Job["role"]): Job | null {
  for (let i = jobs.length - 1; i >= 0; i--) {
    const job = jobs[i]!;
    if (!role || job.role === role) return job;
  }
  return null;
}

/** Concise status label and CSS tone for a gap row in the virtual cut strip. */
export function gapStatusSummary(pair: GapPair, jobs: readonly Job[]): { text: string; tone: "idle" | "run" | "ok" | "bad" } {
  const active = jobs.find((j) => j.state === "running");
  if (active) {
    return { text: `${Math.round(active.progress * 100)}%`, tone: "run" };
  }
  if (jobs.some((j) => j.state === "queued")) {
    return { text: "queued", tone: "run" };
  }
  // Candidates were made but not linked to the gap (a full disk): say so before anything older.
  if (jobs.some((j) => j.saveError != null)) {
    return { text: "not saved", tone: "bad" };
  }
  if (pair.gap?.transition) {
    return { text: pair.gap.transition, tone: "ok" };
  }
  const chosenCount = pair.gap?.chosen.length ?? 0;
  if (chosenCount > 0) {
    return { text: `✓${chosenCount}`, tone: "ok" };
  }
  if (pair.gap?.clip) {
    return { text: "clip", tone: "ok" };
  }
  const candCount = stagingCandidates(pair.gap).length;
  if (candCount > 0) {
    return { text: `${candCount} cand`, tone: "idle" };
  }
  if (jobs.some((j) => j.state === "failed")) {
    return { text: "failed", tone: "bad" };
  }
  return { text: "empty", tone: "idle" };
}

/** Appends `path` to the gap's chosen sequence if not already present (FR-9). */
export function acceptCandidate(chosen: readonly string[], path: string): string[] {
  if (chosen.includes(path)) return [...chosen];
  return [...chosen, path];
}

/** Removes `path` from the gap's chosen sequence. */
export function removeChosen(chosen: readonly string[], path: string): string[] {
  return chosen.filter((item) => item !== path);
}

/** Moves a chosen candidate left (`-1`) or right (`1`) within the chosen sequence. */
export function moveChosen(chosen: readonly string[], index: number, delta: -1 | 1): string[] {
  const target = index + delta;
  if (index < 0 || index >= chosen.length || target < 0 || target >= chosen.length) {
    return [...chosen];
  }
  const next = [...chosen];
  const item = next[index]!;
  next[index] = next[target]!;
  next[target] = item;
  return next;
}

/**
 * Picks the best plugin for a role: the user's default for the role (`defaultId`, the app setting
 * `plugins.default.<role>`) when it is ready, then ready preferred IDs, then any ready plugin, else
 * the first registered. A default that is gone or unavailable falls back to that built-in order.
 */
export function preferredPlugin(
  plugins: readonly Plugin[],
  role: Schema<"Role">,
  preferredIds: readonly string[],
  defaultId: string | null = null,
): Plugin | null {
  const matching = plugins.filter((p) => p.role === role);
  if (matching.length === 0) return null;
  const ready = matching.filter((p) => p.unavailableReason === null);
  const chosen = defaultId ? ready.find((p) => p.id === defaultId) : undefined;
  if (chosen) return chosen;
  for (const id of preferredIds) {
    const match = ready.find((p) => p.id === id);
    if (match) return match;
  }
  return ready[0] ?? matching[0] ?? null;
}

/** Parses `plugin@version` stored on `Gap.runs[*].plugin` into `{ id, version }`. */
export function splitPluginRef(ref: string): { id: string; version: string | null } {
  const at = ref.lastIndexOf("@");
  if (at <= 0) return { id: ref, version: null };
  return { id: ref.slice(0, at), version: ref.slice(at + 1) };
}

export interface WaitForJobOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
}

const TERMINAL_STATES = new Set<Job["state"]>(["succeeded", "failed", "cancelled"]);

function abortError(): Error {
  const err = new Error("Aborted");
  err.name = "AbortError";
  return err;
}

/**
 * Waits for a submitted job to reach a terminal state via core events, supporting cancellation
 * via `AbortSignal`. The job is also fetched once up front (already-finished / cached jobs)
 * and again whenever the event stream (re)opens, so a job that finishes before the stream is
 * connected is not missed. `timeoutMs` counts only from when the job starts running, never
 * while it waits in the queue.
 */
export function waitForJobResult(
  getJob: (jobId: string) => Promise<Job>,
  subscribe: (onEvent: (event: CoreEvent) => void, onOpen: () => void) => () => void,
  jobId: string,
  { signal, timeoutMs = 120_000 }: WaitForJobOptions = {},
): Promise<Job> {
  if (signal?.aborted) {
    return Promise.reject(abortError());
  }
  return new Promise<Job>((resolve, reject) => {
    let settled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let unsubscribe = () => {};

    const cleanup = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      unsubscribe();
      signal?.removeEventListener("abort", onAbort);
    };

    const finish = (cb: () => void) => {
      if (settled) return;
      settled = true;
      cleanup();
      cb();
    };

    const startTimer = () => {
      if (settled || timer !== null) return;
      timer = setTimeout(() => {
        finish(() => reject(new Error(`Timed out waiting for job ${jobId}.`)));
      }, timeoutMs);
    };

    const observe = (job: Job) => {
      if (TERMINAL_STATES.has(job.state)) {
        finish(() => resolve(job));
      } else if (job.state === "running") {
        startTimer();
      }
    };

    const onAbort = () => finish(() => reject(abortError()));

    const check = () => {
      if (settled) return;
      void getJob(jobId).then(
        (job) => observe(job),
        (err: unknown) => {
          finish(() => reject(err instanceof Error ? err : new Error(String(err))));
        },
      );
    };

    signal?.addEventListener("abort", onAbort, { once: true });

    const stop = subscribe((event) => {
      if ((event.type === "job.changed" || event.type === "job.progress") && event.job.id === jobId) {
        observe(event.job);
      }
    }, check);
    if (settled) {
      stop();
    } else {
      unsubscribe = stop;
    }

    check();
  });
}

/** Evaluations grouped by candidate path, each list ordered by plugin reference. */
export function evaluationsByCandidate(evaluations: readonly CandidateEvaluation[]): Map<string, CandidateEvaluation[]> {
  const byPath = new Map<string, CandidateEvaluation[]>();
  for (const evaluation of evaluations) {
    const list = byPath.get(evaluation.candidate) ?? [];
    list.push(evaluation);
    byPath.set(evaluation.candidate, list);
  }
  for (const list of byPath.values()) list.sort((x, y) => x.plugin.localeCompare(y.plugin));
  return byPath;
}

/**
 * The score shown on a candidate: from `pluginId` when given and present, otherwise the mean of
 * every plugin's score. `null` when no plugin returned a score.
 */
export function candidateScore(evaluations: readonly CandidateEvaluation[] | undefined, pluginId?: string | null): number | null {
  if (!evaluations) return null;
  if (pluginId) {
    const own = evaluations.find((e) => splitPluginRef(e.plugin).id === pluginId);
    if (own && own.score !== null) return own.score;
  }
  const scores = evaluations.map((e) => e.score).filter((s): s is number => s !== null);
  if (scores.length === 0) return null;
  return scores.reduce((sum, s) => sum + s, 0) / scores.length;
}

/** Two decimals, as in the wireframe (`0.83`); scores outside 0..1 are shown as they are. */
export function formatScore(score: number | null): string {
  return score === null ? "–" : score.toFixed(2);
}

/**
 * Staging candidates in the chosen order. `score` puts the best score first, unscored candidates
 * last, and keeps the generated order between equal scores (the sort is stable).
 */
export function sortCandidates(
  candidates: readonly StagingCandidate[],
  byPath: ReadonlyMap<string, readonly CandidateEvaluation[]>,
  sort: CandidateSort,
  pluginId?: string | null,
): StagingCandidate[] {
  if (sort === "generated") return [...candidates];
  const scored = candidates.map((candidate, index) => ({ candidate, index, score: candidateScore(byPath.get(candidate.path), pluginId) }));
  scored.sort((x, y) => {
    if (x.score === null || y.score === null) {
      if (x.score === y.score) return x.index - y.index;
      return x.score === null ? 1 : -1;
    }
    return y.score - x.score || x.index - y.index;
  });
  return scored.map((s) => s.candidate);
}

/**
 * Candidate paths to send to an evaluate plugin: those it has not judged yet, or every candidate
 * when it has judged them all (a re-run, for example after changing its settings).
 */
export function candidatesToEvaluate(
  candidates: readonly StagingCandidate[],
  evaluations: readonly CandidateEvaluation[],
  pluginId: string,
): { paths: string[]; rerun: boolean } {
  const judged = new Set(evaluations.filter((e) => splitPluginRef(e.plugin).id === pluginId).map((e) => e.candidate));
  const missing = candidates.filter((c) => !judged.has(c.path)).map((c) => c.path);
  if (missing.length > 0 || candidates.length === 0) return { paths: missing, rerun: false };
  return { paths: candidates.map((c) => c.path), rerun: true };
}

/** A gap's class: what kind of change lies between its two keys. */
export type GapClass = Schema<"GapClassInfo">["value"];
export type GapTransition = NonNullable<Gap["transition"]>;

export const GAP_CLASSES: readonly GapClass[] = ["same-shot", "cut", "large-motion"];
export const GAP_TRANSITIONS: readonly GapTransition[] = ["cut", "fade", "zoom"];

export const GAP_CLASS_LABELS: Record<GapClass, string> = {
  "same-shot": "Same shot",
  cut: "Cut",
  "large-motion": "Large motion",
};

/** Short labels for the cut strip. */
export const GAP_CLASS_SHORT: Record<GapClass, string> = {
  "same-shot": "shot",
  cut: "cut",
  "large-motion": "motion",
};

export const GAP_CLASS_HINTS: Record<GapClass, string> = {
  "same-shot": "Same camera and background, a small change: interpolation fits.",
  cut: "A scene or camera change: a plain transition or a bridging still fits better than interpolation.",
  "large-motion": "The same scene with a big change: an image-to-video model with a prompt fits.",
};

/** The capability a generate or motion plugin declares to be suggested for a class (core `ROUTE_CAPABILITIES`). */
export const ROUTE_CAPABILITIES: Record<GapClass, string> = {
  "same-shot": "route_same_shot",
  cut: "route_cut",
  "large-motion": "route_large_motion",
};

const isReady = (plugin: Plugin) => plugin.unavailableReason === null;

/** Plugins the Fill workspace can run for a gap: generate plugins (stills) and motion plugins (clips). */
export function enginePlugins(plugins: readonly Plugin[]): Plugin[] {
  return plugins.filter((p) => p.role === "generate" || p.role === "motion");
}

/** The prompt plugin that classifies gaps: a ready one with the `gap_class` capability, preferred ids first. */
export function gapClassifier(plugins: readonly Plugin[], preferredIds: readonly string[]): Plugin | null {
  const ready = plugins.filter((p) => p.role === "prompt" && p.capabilities.includes("gap_class") && isReady(p));
  return preferredIds.map((id) => ready.find((p) => p.id === id)).find((p) => p !== undefined) ?? ready[0] ?? null;
}

export interface RouteSuggestion {
  /** The engine suggested for the class: the first ready plugin that declares it suits the class. */
  engine: Plugin | null;
  /** A plain transition is a first-class choice for this class (cut gaps), not a failure. */
  transition: boolean;
}

/** What the Fill workspace suggests for a gap of `gapClass`. Nothing is suggested for an unclassified gap. */
export function suggestRoute(gapClass: GapClass | null | undefined, plugins: readonly Plugin[]): RouteSuggestion {
  if (!gapClass) return { engine: null, transition: false };
  const capability = ROUTE_CAPABILITIES[gapClass];
  const engine = enginePlugins(plugins).find((p) => p.capabilities.includes(capability) && isReady(p)) ?? null;
  return { engine, transition: gapClass === "cut" };
}

/**
 * The engine that runs for a gap: the author's choice for that gap if it still exists, else a ready generate
 * plugin (preferred ids first). The suggestion for the gap's class is offered, not applied: Fill makes key
 * stills first and video comes last (docs/plan.md, "Product core"), so a motion suggestion never silently
 * turns a gap's default into a clip.
 */
export function routedEngine(
  plugins: readonly Plugin[],
  override: string | undefined,
  preferredIds: readonly string[],
  defaultId: string | null = null,
): Plugin | null {
  const chosen = override ? enginePlugins(plugins).find((p) => p.id === override) : undefined;
  return chosen ?? preferredPlugin(plugins, "generate", preferredIds, defaultId);
}

// ------------------------------------------------------------------ motion clips (FR-15)

export type GapClip = Schema<"GapClip">;
export type MotionLimits = Schema<"MotionLimitsView">;

/** A run made by a motion plugin: plugin ids start with their role (`motion.<name>`). */
export function isMotionRun(run: { plugin: string }): boolean {
  return splitPluginRef(run.plugin).id.startsWith("motion.");
}

/** A run made by an upscale plugin from a gap's clip. */
export function isUpscaleRun(run: { plugin: string }): boolean {
  return splitPluginRef(run.plugin).id.startsWith("upscale.");
}

/** A run whose outputs are clips: motion and upscale runs. */
export function isClipRun(run: { plugin: string }): boolean {
  return isMotionRun(run) || isUpscaleRun(run);
}

export interface ClipEntry {
  path: string;
  plugin: string;
  elapsedSec: number | null;
}

/** Clip file types the core stores and serves (`CLIP_MEDIA_TYPES` in core/src/komadirector/project/model.py). */
export const CLIP_EXTENSIONS = [".gif", ".webp", ".mp4", ".webm"] as const;

/** Whether `path` has a clip file type; a motion plugin may also write other files (stills, logs). */
export function isClipFile(path: string): boolean {
  const lower = path.toLowerCase();
  return CLIP_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

/** The gap's clip files, newest run first, each path once. */
export function gapClips(gap: Gap | null): ClipEntry[] {
  if (!gap) return [];
  const seen = new Set<string>();
  const clips: ClipEntry[] = [];
  for (let r = gap.runs.length - 1; r >= 0; r--) {
    const run = gap.runs[r]!;
    if (!isMotionRun(run)) continue;
    for (const path of run.outputs) {
      if (seen.has(path) || !isClipFile(path)) continue;
      seen.add(path);
      clips.push({ path, plugin: run.plugin, elapsedSec: run.elapsedSec });
    }
  }
  return clips;
}

/** Played with `<video>`; GIF and WebP clips are animated images. */
export function isVideoFile(path: string): boolean {
  return /\.(mp4|webm)$/i.test(path);
}

/** Clamps a frame count to what the plugin can make. */
export function clampFrames(frames: number, limits: MotionLimits | null | undefined): number {
  const whole = Number.isFinite(frames) ? Math.round(frames) : 1;
  const min = limits?.minFrames ?? 1;
  const max = limits?.maxFrames ?? Number.POSITIVE_INFINITY;
  return Math.min(max, Math.max(min, whole));
}

/** Clip files of the gap's upscale runs, newest first, each path once. */
export function gapUpscales(gap: Gap | null): ClipEntry[] {
  if (!gap) return [];
  const seen = new Set<string>();
  const clips: ClipEntry[] = [];
  for (let r = gap.runs.length - 1; r >= 0; r--) {
    const run = gap.runs[r]!;
    if (!isUpscaleRun(run)) continue;
    for (const path of run.outputs) {
      if (seen.has(path) || !isClipFile(path)) continue;
      seen.add(path);
      clips.push({ path, plugin: run.plugin, elapsedSec: run.elapsedSec });
    }
  }
  return clips;
}

export type ClipFit = "contain" | "cover";

/**
 * The size a `width`×`height` clip is drawn at in a `frame` with `fit`: what an upscaler is asked for.
 * `contain` fits inside the frame, `cover` fills it (and is cropped). Whole pixels, at least 1.
 */
export function fittedClipSize(
  clip: { width: number; height: number },
  frame: { width: number; height: number },
  fit: ClipFit,
): { width: number; height: number } {
  const pick = fit === "cover" ? Math.max : Math.min;
  const scale = pick(frame.width / clip.width, frame.height / clip.height);
  return { width: Math.max(1, Math.round(clip.width * scale)), height: Math.max(1, Math.round(clip.height * scale)) };
}

/** One second at the plugin's own frame rate (or the project's), within the plugin's frame range. */
export function defaultClipFrames(limits: MotionLimits | null | undefined, projectFps: number): number {
  return clampFrames(limits?.fps ?? projectFps, limits);
}

function aspectLabel(width: number, height: number): string {
  const gcd = (a: number, b: number): number => (b === 0 ? a : gcd(b, a % b));
  const d = gcd(width, height);
  return `${width / d}:${height / d}`;
}

/** "64×40 (8:5) · 2–16 frames · 8 fps", or null when the plugin declares nothing that limits it. */
export function describeMotionLimits(limits: MotionLimits | null | undefined): string | null {
  if (!limits) return null;
  const parts: string[] = [];
  if (limits.sizes.length > 0) {
    parts.push(limits.sizes.map((s) => `${s.width}×${s.height} (${aspectLabel(s.width, s.height)})`).join(", "));
  }
  if (limits.maxFrames !== null) parts.push(`${limits.minFrames}–${limits.maxFrames} frames`);
  else if (limits.minFrames > 1) parts.push(`at least ${limits.minFrames} frames`);
  if (limits.fps !== null) parts.push(`${limits.fps} fps`);
  return parts.length > 0 ? parts.join(" · ") : null;
}

/** "8 frames · 8 fps · 64×40", from what the plugin reported for the gap's clip. */
export function describeClip(clip: GapClip): string {
  return [
    clip.frames !== null ? `${clip.frames} frames` : null,
    clip.fps !== null ? `${clip.fps} fps` : null,
    clip.width !== null && clip.height !== null ? `${clip.width}×${clip.height}` : null,
  ].filter(Boolean).join(" · ");
}

/** A typed prompt text the core did not save, and why. */
export interface RefusedPrompt {
  gap: Pick<GapPair, "key" | "after" | "before">;
  negative: boolean;
  reason: string;
}

/**
 * What the user is told about typed prompts that are not saved: one line per gap and reason, the gap on screen
 * (`shown`, its key) first. Another gap is named by its cuts, as in the list of selected gaps.
 */
export function refusedPromptTexts(refused: readonly RefusedPrompt[], shown: string): string[] {
  const lines = new Map<string, RefusedPrompt[]>();
  for (const one of [...refused].sort((a, b) => Number(b.gap.key === shown) - Number(a.gap.key === shown))) {
    const line = `${one.gap.key} ${one.reason}`;
    lines.set(line, [...(lines.get(line) ?? []), one]);
  }
  return [...lines.values()].map((ones) => {
    const { gap, reason } = ones[0]!;
    const negative = ones.some((one) => one.negative);
    const both = negative && ones.some((one) => !one.negative);
    const what = both ? "The prompt and the negative prompt" : negative ? "The negative prompt" : "The prompt";
    const where = gap.key === shown ? "" : ` of ${gap.after.id}→${gap.before.id}`;
    return `${what}${where} ${both ? "are" : "is"} not saved: ${reason.replace(/\.$/, "")}. The text stays in its field.`;
  });
}
