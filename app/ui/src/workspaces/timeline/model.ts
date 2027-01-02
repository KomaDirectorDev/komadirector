/** Pure helpers for the Timeline workspace (FR-14). No React, no core calls. */
import type { Schema } from "@komadirector/core-client";
import type { ImageSource } from "../fill/model.ts";

export type TimelineItem = Schema<"TimelineItem">;
export type TimelineField = TimelineItem["edited"][number];
export type TimelineEdit = Omit<Schema<"TimelineItemEditRequest">, "folder" | "ref">;

/** Camera presets offered in the inspector; the storyboard renderer knows the first four (FR-14). */
export const MOTIONS = ["static", "zoom_in", "zoom_out", "pan_ltr", "pan_rtl", "tilt_up", "tilt_down"] as const;
/** Transitions into an item (FR-14). */
export const TRANSITIONS = ["cut", "fade"] as const;
/** How a clip item fills the frame: letterboxed, or filled and cropped. */
export const FITS = ["contain", "cover"] as const;
/** How a clip item's frames fill its duration. */
export const RETIMES = ["stretch", "hold"] as const;

/** Whether the item plays a gap's clip rather than a still image. */
export function isClipItem(item: Pick<TimelineItem, "kind">): boolean {
  return item.kind === "clip";
}

/** What the track shows under an item's name: its motion preset, or a clip's fit. */
export function itemSummary(item: TimelineItem): string {
  return isClipItem(item) ? `clip · ${item.fit ?? "contain"}` : presetLabel(item.motion);
}

/** The offered options, plus the current value when it is not one of them (an imported or gap transition). */
export function optionsWith(options: readonly string[], current: string): string[] {
  return options.includes(current) ? [...options] : [...options, current];
}

/** A preset name as shown to the author: `zoom_in` → `zoom in`. */
export function presetLabel(name: string): string {
  return name.replaceAll("_", " ");
}

/** Whole frames for a duration in seconds, at least one; null when the text is not a positive number. */
export function secondsToFrames(seconds: string, fps: number): number | null {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value <= 0 || seconds.trim() === "") return null;
  return Math.max(1, Math.round(value * fps));
}

/** A positive whole number of frames, or null. */
export function parseFrames(text: string): number | null {
  const value = Number(text);
  return Number.isInteger(value) && value > 0 && text.trim() !== "" ? value : null;
}

/** The focus point for a click at (x, y) inside a box of `width`×`height`, as fractions rounded to 0.001. */
export function focusAt(x: number, y: number, width: number, height: number): [number, number] {
  const fraction = (value: number, size: number) =>
    size > 0 ? Math.round(Math.min(1, Math.max(0, value / size)) * 1000) / 1000 : 0.5;
  return [fraction(x, width), fraction(y, height)];
}

/** What the item shows: a cut (its preprocessed image when there is one) or a chosen file. */
export function itemImage(item: TimelineItem, cuts: readonly { id: string; derived?: string | null }[]): ImageSource {
  const cut = cuts.find((candidate) => candidate.id === item.ref);
  return cut ? { kind: "cut", cutId: cut.id, derived: Boolean(cut.derived) } : { kind: "file", relPath: item.ref };
}

/** The end of the timeline in frames. */
export function totalFrames(timeline: readonly TimelineItem[]): number {
  return timeline.reduce((end, item) => Math.max(end, item.timeFrames + item.durationFrames), 0);
}

/** An item by its ref and how many items with that ref come before it, so a selection survives a rebuild. */
export interface ItemKey {
  ref: string;
  occurrence: number;
}

export function itemKey(timeline: readonly { ref: string }[], index: number): ItemKey | null {
  const item = timeline[index];
  if (!item) return null;
  return { ref: item.ref, occurrence: timeline.slice(0, index).filter((other) => other.ref === item.ref).length };
}

/** The index of the item with `key`, or -1 when it is no longer on the timeline. */
export function indexOfKey(timeline: readonly { ref: string }[], key: ItemKey | null): number {
  if (!key) return -1;
  let seen = 0;
  for (const [index, item] of timeline.entries()) {
    if (item.ref !== key.ref) continue;
    if (seen === key.occurrence) return index;
    seen += 1;
  }
  return -1;
}

const FIELD_LABELS: Record<TimelineField, string> = {
  durationFrames: "duration",
  motion: "motion",
  focus: "focus",
  transition: "transition",
  fit: "fit",
  retime: "retime",
};

/** "pick.png (duration, transition)" for each item with edits that a rebuild could not keep. */
export function droppedEditsText(
  dropped: readonly { ref: string; edited: readonly TimelineField[] }[],
  labelOf: (ref: string) => string,
): string {
  return dropped.map((item) => `${labelOf(item.ref)} (${item.edited.map((field) => FIELD_LABELS[field]).join(", ")})`).join("; ");
}

/**
 * The gap `[after, before]` whose transition plays into item `index`: the previous item and this one
 * are adjacent cuts, so the gap between them plays no frames. The core saves a transition edit on
 * that item to the gap, so Fill and the timeline show one value.
 */
export function transitionGap(timeline: readonly { ref: string }[], cutIds: readonly string[], index: number): [string, string] | null {
  const previous = timeline[index - 1];
  const item = timeline[index];
  if (index <= 0 || !previous || !item) return null;
  const at = cutIds.indexOf(previous.ref);
  return at >= 0 && cutIds[at + 1] === item.ref ? [previous.ref, item.ref] : null;
}

/** The gap whose transition plays into item `index`, only while that gap holds one (`Gap.transition`). */
export function gapTransitionSource(
  timeline: readonly { ref: string }[],
  cutIds: readonly string[],
  gaps: readonly { after: string; before: string; transition?: string | null }[],
  index: number,
): [string, string] | null {
  const pair = transitionGap(timeline, cutIds, index);
  return pair && gaps.some((gap) => gap.after === pair[0] && gap.before === pair[1] && gap.transition) ? pair : null;
}

/** Where an item inside a root gap sits on the timeline, and what editing its duration moves. */
export interface ItemGapContext {
  after: string;
  before: string;
  lengthFrames: number;
  nextBoundary: "key" | "image" | "end";
}

/**
 * If timeline item `index` sits inside an active root gap `(after, before)`, returns that gap's
 * total length and what boundary editing this item's duration moves (docs/plan.md §7, rule 2).
 */
export function itemGapContext(
  timeline: readonly { ref: string; durationFrames: number }[],
  cutIds: readonly string[],
  keys: readonly { source: string }[],
  index: number,
): ItemGapContext | null {
  if (index < 0 || index >= timeline.length) return null;
  const cutIndices = new Map<string, number>();
  let cutPos = 0;
  for (let i = 0; i < timeline.length && cutPos < cutIds.length; i++) {
    if (timeline[i]!.ref === cutIds[cutPos]) {
      cutIndices.set(cutIds[cutPos]!, i);
      cutPos += 1;
    }
  }
  const keySources = new Set(keys.map((k) => k.source));
  for (let i = 0; i + 1 < cutIds.length; i++) {
    const after = cutIds[i]!;
    const before = cutIds[i + 1]!;
    const start = cutIndices.get(after);
    const end = cutIndices.get(before);
    if (start === undefined || end === undefined || start >= end) continue;
    if (index > start && index < end) {
      let lengthFrames = 0;
      for (let j = start + 1; j < end; j++) lengthFrames += timeline[j]!.durationFrames;
      const nextItem = index + 1 < end ? timeline[index + 1] : undefined;
      const nextBoundary: ItemGapContext["nextBoundary"] = !nextItem
        ? "end"
        : keySources.has(nextItem.ref)
          ? "key"
          : "image";
      return { after, before, lengthFrames, nextBoundary };
    }
  }
  return null;
}

/** Inspector note for an item inside a gap, as drawn in scenario step 6 (`inside gap … · moves the next key`). */
export function gapDurationHint(context: ItemGapContext, labelOf: (ref: string) => string): string {
  const pair = `${labelOf(context.after)} → ${labelOf(context.before)}`;
  if (context.nextBoundary === "key") return `inside gap ${pair} · moves the next key`;
  if (context.nextBoundary === "image") return `inside gap ${pair} · moves the next image`;
  return `inside gap ${pair} · moves the gap end`;
}

interface ClipLike {
  frames?: number | null;
  fps?: number | null;
  width?: number | null;
  height?: number | null;
}

/** A gap's clip as the timeline needs it (`GapClip` in the core API). */
export type GapClipLike = ClipLike & { path: string; upscaled?: (ClipLike & { path: string }) | null };
type GapLike = { clip?: GapClipLike | null; children?: readonly unknown[] };

/** The clip of the gap (at any depth) whose clip is at `ref`, or null. */
export function findGapClip(ref: string, gaps: readonly GapLike[]): GapClipLike | null {
  for (const entry of gaps) {
    if (entry.clip?.path === ref) return entry.clip;
    const inner = findGapClip(ref, (entry.children ?? []) as readonly GapLike[]);
    if (inner) return inner;
  }
  return null;
}

/** "8 frames · 8 fps · 64×40 · upscaled to 256×160" for the gap clip at `ref`, or null. */
export function clipInfo(ref: string, gaps: readonly GapLike[]): string | null {
  const clip = findGapClip(ref, gaps);
  if (!clip) return null;
  const parts = [
    clip.frames ? `${clip.frames} frames` : null,
    clip.fps ? `${clip.fps} fps` : null,
    clip.width && clip.height ? `${clip.width}×${clip.height}` : null,
    clip.upscaled
      ? `upscaled${clip.upscaled.width && clip.upscaled.height ? ` to ${clip.upscaled.width}×${clip.upscaled.height}` : ""}`
      : null,
  ];
  return parts.filter(Boolean).join(" · ");
}
