import type { Schema } from "@komadirector/core-client";
import type { Gap, GapPair, ImageSource } from "./model.ts";

export type PairNote = NonNullable<Gap["pairNote"]>;
export type FlipbookFps = 8 | 12;

export interface FlipbookFrame {
  id: string;
  source: ImageSource;
  ticks: number;
  transition: { before: string; note: PairNote | null } | null;
}

function leaves(gap: Gap): Gap[] {
  return gap.children.length ? gap.children.flatMap(leaves) : [gap];
}

/** Convert timed intent marks to frame holds, with at least one display tick per key. */
function holdTicks(ids: string[], root: Gap | null): number[] {
  const intervals = ids.length - 1;
  const steps = root?.intent?.steps ?? [];
  const links = root && "intentKeyIds" in root ? root.intentKeyIds as (string | null)[] : [];
  const anchors = new Map<number, number>([[0, 0], [intervals, 1]]);
  if (!links.some(Boolean)) {
    const ordered = steps.map(({ at }) => at).sort((a, b) => a - b);
    // Assign unlinked beats in order across the intermediate keys.
    ordered.forEach((at, i) => {
      const index = Math.round((i + 1) * intervals / (ordered.length + 1));
      if (index > 0 && index < intervals) anchors.set(index, at);
    });
  } else {
    links.forEach((id, i) => {
      const index = id ? ids.indexOf(id) : -1;
      if (index > 0 && index < intervals && steps[i]) anchors.set(index, steps[i].at);
    });
  }
  const holds = Array<number>(ids.length).fill(1);
  const sorted = [...anchors.entries()].sort(([a], [b]) => a - b);
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i]![1] < sorted[i - 1]![1]) return Array<number>(ids.length).fill(1);
  }
  for (let i = 1; i < sorted.length; i++) {
    const [start, from] = sorted[i - 1]!;
    const [end, to] = sorted[i]!;
    for (let frame = start; frame < end; frame++) {
      holds[frame] = Math.max(1, (to - from) * intervals / (end - start));
    }
  }
  return holds;
}

/** Walk active gap leaves in key order. Chosen candidates enter playback only after key acceptance. */
export function flipbookFrames(project: Schema<"Project">, pairs: readonly GapPair[]): FlipbookFrame[] {
  const cuts = new Map(project.cuts.map((cut) => [cut.id, cut]));
  const keys = new Map(project.keys.map((key) => [key.id, key]));
  const source = (id: string): ImageSource | undefined => {
    const key = keys.get(id);
    if (key?.kind === "output") return { kind: "file", relPath: key.source };
    const cut = cuts.get(key?.source ?? id);
    if (cut) return { kind: "cut", cutId: cut.id, derived: cut.derived !== null };
  };
  const includedGapIds = new Set(pairs.flatMap((pair) => (pair.gap?.id ? [pair.gap.id] : [])));
  const topPairs = pairs.filter((pair) => !pair.gap?.parentId || !includedGapIds.has(pair.gap.parentId));
  const frames: FlipbookFrame[] = [];
  for (const { gap, after, before } of topPairs) {
    const segments = new Map(gap ? leaves(gap).map((leaf) => [leaf.after, leaf]) : []);
    const ids = [after.id];
    const notes: (PairNote | null)[] = [];
    while (ids.at(-1) !== before.id) {
      const leaf = segments.get(ids.at(-1)!);
      const end = leaf?.before ?? before.id;
      if (ids.includes(end) || !source(end)) return [];
      ids.push(end);
      notes.push(leaf?.pairNote ?? null);
    }
    const holds = holdTicks(ids, gap);
    if (frames.at(-1)?.id === after.id) frames.pop();
    ids.forEach((id, i) => {
      const next = ids[i + 1];
      frames.push({
        id,
        source: source(id)!,
        ticks: holds[i]!,
        transition: next ? { before: next, note: notes[i] ?? null } : null,
      });
    });
  }
  return frames;
}
