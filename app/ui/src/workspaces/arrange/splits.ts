/** Pure polygon geometry & editing helpers for Arrange page-view split editing (FR-3). */
import { CoreError } from "@komadirector/core-client";

export type Point = [number, number];
export type Polygon = Point[];

export interface Bounds {
  minX: number;
  minY: number;
  maxX: number;
  maxY: number;
  width: number;
  height: number;
}

const round2 = (n: number): number => Math.round(n * 100) / 100;

export function clampPoint(point: Point, width: number, height: number): Point {
  return [
    round2(Math.min(width, Math.max(0, point[0]))),
    round2(Math.min(height, Math.max(0, point[1]))),
  ];
}

export function polygonBounds(poly: readonly Point[]): Bounds {
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const [x, y] of poly) {
    if (x < minX) minX = x;
    if (y < minY) minY = y;
    if (x > maxX) maxX = x;
    if (y > maxY) maxY = y;
  }
  return { minX, minY, maxX, maxY, width: Math.max(0, maxX - minX), height: Math.max(0, maxY - minY) };
}

export function polygonCentroid(poly: readonly Point[]): Point {
  if (poly.length === 0) return [0, 0];
  let sx = 0;
  let sy = 0;
  for (const [x, y] of poly) {
    sx += x;
    sy += y;
  }
  return [sx / poly.length, sy / poly.length];
}

export function edgeMidpoints(poly: readonly Point[]): Point[] {
  const mids: Point[] = [];
  for (let i = 0; i < poly.length; i++) {
    const a = poly[i]!;
    const b = poly[(i + 1) % poly.length]!;
    mids.push([round2((a[0] + b[0]) / 2), round2((a[1] + b[1]) / 2)]);
  }
  return mids;
}

export function moveVertex(poly: readonly Point[], vertexIndex: number, target: Point, width: number, height: number): Polygon {
  const clamped = clampPoint(target, width, height);
  return poly.map((p, i) => (i === vertexIndex ? clamped : [p[0], p[1]]));
}

export function insertVertex(poly: readonly Point[], edgeIndex: number, target: Point, width: number, height: number): Polygon {
  const clamped = clampPoint(target, width, height);
  const next = poly.map<Point>((p) => [p[0], p[1]]);
  next.splice(edgeIndex + 1, 0, clamped);
  return next;
}

export function removeVertex(poly: readonly Point[], vertexIndex: number): Polygon {
  if (poly.length <= 3) return poly.map<Point>((p) => [p[0], p[1]]);
  return poly.filter((_, i) => i !== vertexIndex).map<Point>((p) => [p[0], p[1]]);
}

export function translatePolygon(poly: readonly Point[], dx: number, dy: number, width: number, height: number): Polygon {
  const b = polygonBounds(poly);
  const clampedDx = Math.min(width - b.maxX, Math.max(-b.minX, dx));
  const clampedDy = Math.min(height - b.maxY, Math.max(-b.minY, dy));
  return poly.map<Point>(([x, y]) => [round2(x + clampedDx), round2(y + clampedDy)]);
}

/** Sutherland-Hodgman clip of a polygon against a single axis-aligned half-plane. */
function clipHalfPlane(
  poly: readonly Point[],
  axis: "x" | "y",
  value: number,
  keepLessOrEqual: boolean,
): Polygon {
  const coord = (p: Point) => (axis === "x" ? p[0] : p[1]);
  const inside = (p: Point) => (keepLessOrEqual ? coord(p) <= value : coord(p) >= value);
  const intersect = (a: Point, b: Point): Point => {
    const ca = coord(a);
    const cb = coord(b);
    const t = cb === ca ? 0 : (value - ca) / (cb - ca);
    return [round2(a[0] + t * (b[0] - a[0])), round2(a[1] + t * (b[1] - a[1]))];
  };

  const out: Polygon = [];
  for (let i = 0; i < poly.length; i++) {
    const cur = poly[i]!;
    const prev = poly[(i + poly.length - 1) % poly.length]!;
    const curIn = inside(cur);
    const prevIn = inside(prev);
    if (curIn) {
      if (!prevIn) out.push(intersect(prev, cur));
      out.push([round2(cur[0]), round2(cur[1])]);
    } else if (prevIn) {
      out.push(intersect(prev, cur));
    }
  }
  return dedupeSequential(out);
}

function dedupeSequential(poly: readonly Point[]): Polygon {
  const out: Polygon = [];
  for (const pt of poly) {
    const prev = out[out.length - 1];
    if (!prev || Math.hypot(pt[0] - prev[0], pt[1] - prev[1]) > 0.05) {
      out.push(pt);
    }
  }
  if (out.length > 1) {
    const first = out[0]!;
    const last = out[out.length - 1]!;
    if (Math.hypot(first[0] - last[0], first[1] - last[1]) <= 0.05) {
      out.pop();
    }
  }
  return out;
}

/**
 * Splits a polygon in two along its horizontal (top / bottom) or vertical (right / left for RTL,
 * or left / right) midline. Returns `[first, second]` or `null` if either half would be degenerate.
 */
export function splitPolygon(
  poly: readonly Point[],
  axis: "horizontal" | "vertical",
  rightToLeft = true,
): [Polygon, Polygon] | null {
  const b = polygonBounds(poly);
  if (axis === "horizontal") {
    if (b.height < 4) return null;
    const midY = round2((b.minY + b.maxY) / 2);
    const top = clipHalfPlane(poly, "y", midY, true);
    const bottom = clipHalfPlane(poly, "y", midY, false);
    if (top.length < 3 || bottom.length < 3) return null;
    return [top, bottom];
  }
  if (b.width < 4) return null;
  const midX = round2((b.minX + b.maxX) / 2);
  const left = clipHalfPlane(poly, "x", midX, true);
  const right = clipHalfPlane(poly, "x", midX, false);
  if (left.length < 3 || right.length < 3) return null;
  return rightToLeft ? [right, left] : [left, right];
}

/** Merges two polygons into their convex hull (Andrew's monotone chain). */
export function mergePolygons(a: readonly Point[], b: readonly Point[]): Polygon {
  const pts: Point[] = [...a, ...b].map(([x, y]) => [round2(x), round2(y)]);
  pts.sort((p, q) => (p[0] !== q[0] ? p[0] - q[0] : p[1] - q[1]));
  const unique: Point[] = [];
  for (const p of pts) {
    const prev = unique[unique.length - 1];
    if (!prev || prev[0] !== p[0] || prev[1] !== p[1]) unique.push(p);
  }
  if (unique.length <= 3) return unique;

  const cross = (o: Point, p: Point, q: Point) => (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0]);
  const lower: Point[] = [];
  for (const p of unique) {
    while (lower.length >= 2 && cross(lower[lower.length - 2]!, lower[lower.length - 1]!, p) <= 0) {
      lower.pop();
    }
    lower.push(p);
  }
  const upper: Point[] = [];
  for (let i = unique.length - 1; i >= 0; i--) {
    const p = unique[i]!;
    while (upper.length >= 2 && cross(upper[upper.length - 2]!, upper[upper.length - 1]!, p) <= 0) {
      upper.pop();
    }
    upper.push(p);
  }
  lower.pop();
  upper.pop();
  return [...lower, ...upper];
}

/** A sensible default box when the user clicks "Add box" on a page. */
export function defaultNewBox(width: number, height: number, existingCount: number): Polygon {
  const boxW = Math.max(20, Math.round(width * 0.35));
  const boxH = Math.max(20, Math.round(height * 0.25));
  const step = (existingCount % 5) * Math.round(Math.min(width, height) * 0.04);
  const left = Math.min(Math.max(0, width - boxW), Math.round((width - boxW) / 2) + step);
  const top = Math.min(Math.max(0, height - boxH), Math.round((height - boxH) / 2) + step);
  return [
    [left, top],
    [left + boxW, top],
    [left + boxW, top + boxH],
    [left, top + boxH],
  ];
}

export function moveSplitOrder<T>(items: readonly T[], index: number, delta: -1 | 1): T[] {
  const target = index + delta;
  if (index < 0 || index >= items.length || target < 0 || target >= items.length) return [...items];
  const next = [...items];
  const [moved] = next.splice(index, 1);
  next.splice(target, 0, moved!);
  return next;
}

export function polygonsEqual(a: readonly Polygon[], b: readonly Polygon[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const pa = a[i]!;
    const pb = b[i]!;
    if (pa.length !== pb.length) return false;
    for (let j = 0; j < pa.length; j++) {
      if (round2(pa[j]![0]) !== round2(pb[j]![0]) || round2(pa[j]![1]) !== round2(pb[j]![1])) {
        return false;
      }
    }
  }
  return true;
}

export function svgPointsAttr(poly: readonly Point[]): string {
  return poly.map(([x, y]) => `${x},${y}`).join(" ");
}

export interface ProjectRefs {
  gaps: readonly { after: string; before: string }[];
  keys: readonly { kind: string; source: string }[];
  timeline: readonly { ref: string }[];
}

/** Returns which cut IDs in `removedIds` have gaps, keys, or timeline items attached to them. */
export function cutsWithAttachedWork(removedIds: Iterable<string>, project: ProjectRefs): string[] {
  const removed = new Set(removedIds);
  if (removed.size === 0) return [];
  const attached = new Set<string>();
  for (const g of project.gaps) {
    if (removed.has(g.after)) attached.add(g.after);
    if (removed.has(g.before)) attached.add(g.before);
  }
  for (const k of project.keys) {
    if (k.kind === "cut" && removed.has(k.source)) attached.add(k.source);
  }
  for (const t of project.timeline) {
    if (removed.has(t.ref)) attached.add(t.ref);
  }
  return [...attached];
}

/** One cut polygon being edited. */
export interface DraftSplit {
  polygon: Polygon;
  /** The cut it belongs to; null for one the core has not made yet. */
  cutId: string | null;
  /** Its place in the last Apply, which is where the core's answer has the cut made for it. */
  sent?: number;
}

/**
 * The splits edited on after Apply was pressed, once the core saved what was sent: the cuts made for the
 * sent polygons (`savedCutIds`, in the order sent) go to the polygons that came from them. A cut the Apply removed
 * is gone, also when Revert brought its polygon back meanwhile.
 */
export function editedAfterApply(later: readonly DraftSplit[], savedCutIds: readonly (string | null)[]): DraftSplit[] {
  return later.map(({ polygon, cutId, sent }) => ({
    polygon,
    cutId: cutId !== null && savedCutIds.includes(cutId) ? cutId : sent === undefined ? null : (savedCutIds[sent] ?? null),
  }));
}

/** Whether `saved` is what the core makes of `sent`: the same polygons in the same order, on the cuts they had. */
export function holdsSent(saved: readonly DraftSplit[], sent: readonly DraftSplit[]): boolean {
  return (
    polygonsEqual(saved.map((s) => s.polygon), sent.map((s) => s.polygon)) &&
    sent.every((s, i) => s.cutId === null || s.cutId === saved[i]?.cutId)
  );
}

/** Splits the user edited on one saved version of the page. */
export interface EditedSplits {
  /** The page's ID: the edits are no answer to what another page has saved. */
  page: string;
  /** Stands for that version. */
  key: string;
  /** The splits of that version. */
  on: readonly DraftSplit[];
  items: DraftSplit[];
}

/** The splits Apply sent. `answer`: the version the core made of them, once it said so; the page may not show it yet. */
export interface SentSplits extends EditedSplits {
  answer: string | null;
  /** The Apply is over without an answer that tells whether the core took it. */
  lost?: true;
}

/** The core error type when an Apply is refused because the page's saved splits changed meanwhile. */
export const SPLITS_CONFLICT = "SplitsConflictError";

/** Plain-sentence explanation shown when Apply is refused because the saved splits changed first. */
export const SPLITS_CONFLICT_MESSAGE = "The splits were not applied because the saved splits changed first.";

/** The core error type when an Apply is refused because work on a cut it removes, or the order of the cuts, is new to it. */
export const SPLITS_CUTS_CONFLICT = "SplitsCutsConflictError";

/** The core error type when splits are refused because an unfinished job makes something for a cut or gap they remove. */
export const SPLITS_JOB = "SplitsJobError";

/** What the page says for each reason the core refuses an Apply for. */
const APPLY_REFUSALS: ReadonlyMap<string, string> = new Map([
  [SPLITS_CONFLICT, SPLITS_CONFLICT_MESSAGE],
  [SPLITS_CUTS_CONFLICT, "The splits were not applied because work on a cut they remove, or the order of the cuts, changed first."],
  [SPLITS_JOB, "The splits were not applied because a job for a cut or gap they remove has not finished. Wait for it, resume the queue if it is paused, or cancel it, then apply them again."],
]);

/** The plain sentence for an Apply the core refused for one of these reasons; undefined for every other error. */
export const applyRefusal = (error: unknown): string | undefined =>
  error instanceof CoreError ? APPLY_REFUSALS.get(error.type) : undefined;

/** The error message shown for a failed Apply: a plain sentence when the core refused it (`applyRefusal`), never its raw message. */
export function applyErrorMessage(error: unknown): string {
  return applyRefusal(error) ?? (error instanceof Error ? error.message : String(error));
}

/**
 * The error `Apply splits` throws to Save and leaving notices: wraps only an `applyRefusal` with
 * the plain sentence (`cause` kept for `saveCheck`), and passes every other error through unchanged
 * so Save still sees `CoreError` statuses such as another opening's 409.
 */
export function applyThrownError(error: unknown): unknown {
  const refusal = applyRefusal(error);
  return refusal === undefined ? error : new Error(refusal, { cause: error });
}

/**
 * What is left of `sent` once its Apply failed with `error`: nothing when the core refused it. After a lost answer or an
 * error in the core, it can still have applied them, and the next version of the page tells (`shownSplits`).
 */
export function applyFailed(sent: SentSplits, error: unknown): SentSplits | null {
  return error instanceof CoreError && error.status >= 400 && error.status < 500 ? null : { ...sent, lost: true };
}

/**
 * Whether nothing more is to come of an Apply that is answered or lost, now that the page shows the version `savedKey`. While
 * the user is asked about another version than the answer names, it stays: an earlier Apply can have made that one, and
 * the answer can come before the page shows its own version.
 */
export function applyEnded(sent: SentSplits, savedKey: string, savedChanged: boolean): boolean {
  if (savedKey === sent.key) return false;
  return sent.lost === true || (sent.answer !== null && (savedKey === sent.answer || !savedChanged));
}

/** Whether the `saved` splits show that an Apply whose answer was lost went in after all: its error is not true any more. */
export const savedAfterAll = (sent: SentSplits, saved: readonly DraftSplit[]): boolean => sent.lost === true && holdsSent(saved, sent.items);

/** What the page view draws. */
export interface ShownSplits {
  items: DraftSplit[];
  /**
   * The saved splits changed while these were edited: a segmentation ended, or someone else saved others. The
   * user has to choose before Apply, which would put these over the saved ones.
   */
  savedChanged: boolean;
}

/** The splits to show for the saved ones of `page`, whose version is `savedKey`: those edited, also on after Apply, or else the saved ones. */
export function shownSplits(edited: EditedSplits | null, sent: SentSplits | null, page: string, savedKey: string, saved: DraftSplit[]): ShownSplits {
  if (edited?.page !== page) return { items: saved, savedChanged: false };
  if (edited.key === savedKey) return { items: edited.items, savedChanged: false };
  if (sent && edited.key === sent.key) {
    // What was edited after Apply goes on top of the version the Apply made, and only of that. The core's event can
    // show the version before its answer names it, or the answer is lost: then what it holds has to tell.
    const made = sent.answer === null ? holdsSent(saved, sent.items) : savedKey === sent.answer;
    // Without an answer, another version is no sign that these are saved: an earlier Apply can have made it.
    if (edited.items === sent.items && (made || sent.answer !== null)) return { items: saved, savedChanged: false };
    if (made) return { items: editedAfterApply(edited.items, saved.map((s) => s.cutId)), savedChanged: false };
  }
  const polygons = edited.items.map((s) => s.polygon);
  const same = (others: readonly DraftSplit[]) => polygonsEqual(polygons, others.map((s) => s.polygon));
  // Edited back to what it was, or to what is saved now: there is nothing to choose.
  if (same(edited.on) || same(saved)) return { items: saved, savedChanged: false };
  return { items: edited.items, savedChanged: true };
}

/** The user keeps `items` over the `saved` ones: a split whose cut is gone from the page gets a new cut when applied. */
export function keptOver(items: readonly DraftSplit[], saved: readonly DraftSplit[]): DraftSplit[] {
  const cutIds = new Set(saved.map((s) => s.cutId));
  return items.map(({ polygon, cutId }) => ({ polygon, cutId: cutIds.has(cutId) ? cutId : null }));
}
