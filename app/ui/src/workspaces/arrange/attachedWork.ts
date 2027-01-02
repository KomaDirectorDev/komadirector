/** What of the user's work hangs on the cuts of a page, and goes when they do. */
import type { ProjectView } from "../../core/projectRead.ts";
import type { Job } from "../../jobs/model.ts";
import { isCutPreprocessRunning } from "./preprocess.ts";
import { cutsWithAttachedWork } from "./splits.ts";

type Gap = ProjectView["project"]["gaps"][number];

type Cut = Pick<ProjectView["project"]["cuts"][number], "id" | "preprocess">;

/** The cuts of a project, in their order, and what hangs on them. */
export type AttachedProject = Pick<ProjectView["project"], "gaps" | "keys" | "timeline"> & { cuts: readonly Cut[] };

/** What a piece of work is, as the page names it to the user. */
export type WorkKind = "gaps" | "keys" | "timeline items" | "preprocessing steps" | "the order of the cuts";

const isNothing = (value: unknown): boolean =>
  value === null || value === undefined || value === "" || (typeof value === "object" && Object.values(value).every(isNothing));

/** The class of a gap if the user set it: one from a plugin is made anew by itself. */
const ownClass = (gapClass: Gap["gapClass"]) => (gapClass?.by == null ? gapClass : null);

/** Whether the record holds nothing the user would miss: Fill makes one for a gap only to keep its class. */
const isBare = (gap: Gap) =>
  isNothing({ ...gap, after: null, before: null, id: null, parentId: null, leftKey: null, rightKey: null, gapClass: ownClass(gap.gapClass) });

/**
 * The pairs of cuts that stand in another order than a segmentation leaves them in. It puts the cuts of the page
 * (`cutIds`, in the order of its splits) together in that order, where the first of them is, and the cuts between them
 * after them. So there is none while the page's cuts stand as its splits made them, also when they were moved as a whole.
 * By pairs, so that removing a cut is no new order.
 */
function movedPairs(cutIds: readonly string[], cuts: readonly Cut[]): [string, string][] {
  const place = new Map(cutIds.map((id, index) => [id, index]));
  const order = cuts.map((cut) => cut.id);
  const from = order.findIndex((id) => place.has(id));
  const span = order.slice(from, order.findLastIndex((id) => place.has(id)) + 1);
  return span.flatMap((first, index) => span.slice(index + 1).flatMap((second): [string, string][] => {
    const [a, b] = [place.get(first), place.get(second)];
    const kept = a === undefined ? b === undefined : b !== undefined && a < b;
    return kept ? [] : [[first, second]];
  }));
}

/**
 * The question before a segmentation replaces the cuts `cutIds` (in the order of the page's splits); null when nothing
 * hangs on them, so there is nothing to ask.
 */
export function replaceQuestion(cutIds: readonly string[], project: AttachedProject): string | null {
  const own = new Set(cutIds);
  const affected = new Set([
    ...cutsWithAttachedWork(cutIds, project),
    ...project.cuts.filter((cut) => own.has(cut.id) && cut.preprocess.length > 0).map((cut) => cut.id),
    ...movedPairs(cutIds, project.cuts).flat().filter((id) => own.has(id)),
  ]);
  if (affected.size === 0) return null;
  return `Re-segmenting this page will replace ${affected.size} cut(s) that have gaps, keys, timeline items, preprocessing steps, or a changed order. Continue?`;
}

/**
 * The question before Apply splits replaces `savedCutIds` with `keptCutIds` (each in split order);
 * null when nothing is at risk.
 *
 * Covers removed cuts with attached gaps, keys, or timeline items (`cutsWithAttachedWork`), removed
 * cuts with preprocessing steps or an unfinished preprocess job, and a grid-made order of the cuts
 * (`movedPairs`, compared against the surviving cut order Apply leaves) that this Apply changes.
 * Names only what is actually present.
 */
export function applyQuestion(
  savedCutIds: readonly string[],
  keptCutIds: readonly string[],
  project: AttachedProject,
  jobs: readonly (Pick<Job, "role" | "state" | "tag"> & { cutId?: string | null })[] = [],
): string | null {
  const kept = new Set(keptCutIds);
  const removed = savedCutIds.filter((id) => !kept.has(id));
  const removedSet = new Set(removed);
  const attached = cutsWithAttachedWork(removed, project);
  const withSteps = [
    ...new Set([
      ...project.cuts.filter((cut) => removedSet.has(cut.id) && cut.preprocess.length > 0).map((cut) => cut.id),
      ...removed.filter((id) => isCutPreprocessRunning(jobs, id)),
    ]),
  ];
  const atRisk = [...new Set([...attached, ...withSteps])];
  const own = new Set(savedCutIds);
  const ids = project.cuts.map((cut) => cut.id);
  const first = ids.findIndex((id) => own.has(id));
  // Matches the core's placement in `apply_splits` (new splits without a cut id are not in `left`).
  const left = [...ids.slice(0, first), ...keptCutIds, ...ids.slice(first).filter((id) => !own.has(id))];
  const orderChanged =
    movedPairs(savedCutIds, project.cuts).length > 0 &&
    ids.filter((id) => !removedSet.has(id)).some((id, index) => id !== left[index]);
  if (atRisk.length === 0 && !orderChanged) return null;

  const parts: string[] = [];
  if (atRisk.length > 0) {
    const what = atRisk.length === 1 ? `cut ${atRisk[0]}` : `${atRisk.length} cuts`;
    const lost = [
      ...(attached.length > 0 ? ["attached gaps, keys, or timeline items"] : []),
      ...(withSteps.length > 0 ? ["preprocessing steps"] : []),
    ];
    parts.push(`remove ${what} along with ${lost.join(" and ")}`);
  }
  if (orderChanged) {
    parts.push("change the order of the cuts");
  }
  return `Applying these splits will ${parts.join(", and ")}. Continue?`;
}

/**
 * What hangs on the cuts `cutIds` (in the order of the page's splits), like the core takes it away with them
 * (`project/pages.py`).
 * `work`: one entry, with its kind, for each gap with all that is in it, each key, each timeline item the user edited, the
 * preprocessing steps of each cut and each pair of cuts in a changed order, to compare with later. What the app makes by
 * itself is not in it. `places`: the cuts and keys such gaps lie between, and the images and
 * clips in them.
 */
export function attachedTo(cutIds: readonly string[], project: AttachedProject): { work: ReadonlyMap<string, WorkKind>; places: ReadonlySet<string> } {
  const cuts = new Set(cutIds);
  const withChildren = (gap: Gap): Gap[] => [gap, ...gap.children.flatMap(withChildren)];
  const gaps = project.gaps.filter((gap) => cuts.has(gap.after) || cuts.has(gap.before));
  const tree = gaps.flatMap(withChildren);
  const ids = new Set(tree.flatMap((gap) => gap.id ?? []));
  const keys = project.keys.filter((key) => (key.kind === "cut" && cuts.has(key.source)) || (key.parentGapId !== null && ids.has(key.parentGapId)));
  const places = new Set([
    ...cuts,
    ...keys.flatMap((key) => [key.id, key.source]),
    ...tree.flatMap((gap) => [...gap.chosen, ...gap.runs.flatMap((run) => run.outputs), ...(gap.clip ? [gap.clip.path] : [])]),
  ]);
  const entry = (kind: WorkKind, value: unknown): [string, WorkKind] =>
    [`${kind}:${JSON.stringify(value, (name, inner: unknown) => (name === "gapClass" ? ownClass(inner as Gap["gapClass"]) : inner))}`, kind];
  return {
    places,
    work: new Map([
      ...gaps.filter((gap) => !isBare(gap)).map((gap) => entry("gaps", gap)),
      ...keys.map((key) => entry("keys", key)),
      ...project.timeline.filter((item) => places.has(item.ref) && item.edited.length > 0)
        .map((item) => entry("timeline items", [item.ref, item.edited.map((field) => [field, item[field]])])),
      ...project.cuts.filter((cut) => cuts.has(cut.id) && cut.preprocess.length > 0).map((cut) => entry("preprocessing steps", [cut.id, cut.preprocess])),
      ...movedPairs(cutIds, project.cuts).map((pair) => entry("the order of the cuts", pair)),
    ]),
  };
}
