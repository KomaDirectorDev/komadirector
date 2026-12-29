/**
 * The assistant's message editor: what a message carries besides its text, as chips. Cuts, gaps
 * and timeline items come from @-mentions or cuts dragged from the cut strip; images, folders and zips
 * from the paperclip or a drop on the dock. The core checks every reference against the project and tells
 * the agent the ids (`mentions` on `POST /assistant/prompt`). Pure functions, unit-tested.
 */
import type { Schema } from "@komadirector/core-client";
import { ATTACHABLE_EXTENSIONS, MAX_ATTACHMENTS, fileName } from "./model.ts";

type Project = Schema<"Project">;
export type Mention = Schema<"AssistantMention">;

export type Chip =
  | { kind: "cut"; id: string; label: string }
  | { kind: "gap"; after: string; before: string; label: string }
  | { kind: "timeline"; index: number; label: string }
  /** Sent as an image block when the agent takes images, else as a file reference. */
  | { kind: "image"; path: string; label: string }
  /** A folder, a zip or any other file: the agent gets its path. */
  | { kind: "file"; path: string; label: string };

/** The core's limit on references per message. */
export const MAX_MENTIONS = 20;
/** Suggestions the @-menu shows at most. */
export const MAX_SUGGESTIONS = 8;
/** The drag data type of a cut dragged from the cut strip (its id). */
export const CUT_DRAG_TYPE = "application/x-komadirector-cut";

export function chipKey(chip: Chip): string {
  switch (chip.kind) {
    case "cut":
      return `cut:${chip.id}`;
    case "gap":
      return `gap:${chip.after}->${chip.before}`;
    case "timeline":
      return `timeline:${chip.index}`;
    default:
      return `path:${chip.path}`;
  }
}

/** Adds chips once each, within the limits: images up to `MAX_ATTACHMENTS`, all chips up to `MAX_MENTIONS`. */
export function addChips(current: readonly Chip[], added: readonly Chip[]): Chip[] {
  const out = [...current];
  const keys = new Set(out.map(chipKey));
  for (const chip of added) {
    if (keys.has(chipKey(chip)) || out.length >= MAX_MENTIONS) continue;
    if (chip.kind === "image" && out.filter((c) => c.kind === "image").length >= MAX_ATTACHMENTS) continue;
    keys.add(chipKey(chip));
    out.push(chip);
  }
  return out;
}

export function isImagePath(path: string): boolean {
  return (ATTACHABLE_EXTENSIONS as readonly string[]).includes(path.split(".").pop()?.toLowerCase() ?? "");
}

/** Dropped or picked paths as chips: images as images, everything else (folders, zips) as files. */
export function pathChips(paths: readonly string[]): Chip[] {
  return paths.map((path) => ({ kind: isImagePath(path) ? "image" : "file", path, label: fileName(path) }));
}

const cutLabel = (cut: { id: string; name?: string | null }) => cut.name ?? cut.id;

export function cutChip(project: Project, id: string): Chip | null {
  const cut = project.cuts.find((c) => c.id === id);
  return cut ? { kind: "cut", id, label: cutLabel(cut) } : null;
}

/** Everything a message can refer to in the project: cuts, the gaps between neighbours, timeline items. */
export function mentionables(project: Project): Chip[] {
  const cuts = project.cuts;
  const out: Chip[] = cuts.map((c) => ({ kind: "cut", id: c.id, label: cutLabel(c) }));
  for (let i = 0; i + 1 < cuts.length; i++) {
    const a = cuts[i]!;
    const b = cuts[i + 1]!;
    out.push({ kind: "gap", after: a.id, before: b.id, label: `${cutLabel(a)} → ${cutLabel(b)}` });
  }
  project.timeline.forEach((item, index) => {
    const cut = cuts.find((c) => c.id === item.ref);
    out.push({ kind: "timeline", index, label: `#${index + 1} ${cut ? cutLabel(cut) : fileName(item.ref)}` });
  });
  return out;
}

/** The @-mention being typed at the caret: where its "@" is and the text after it, or null. */
export function mentionQuery(text: string, caret: number): { start: number; query: string } | null {
  const before = text.slice(0, caret);
  const m = /(?:^|\s)@([^\s@]*)$/.exec(before);
  if (!m) return null;
  return { start: caret - m[1]!.length - 1, query: m[1]! };
}

/** Suggestions for a query: label matches, those starting with it first, then by kind (cuts, gaps, timeline). */
export function suggestions(all: readonly Chip[], query: string, taken: readonly Chip[] = []): Chip[] {
  const q = query.toLowerCase();
  const used = new Set(taken.map(chipKey));
  const hits = all.filter((c) => !used.has(chipKey(c)) && c.label.toLowerCase().includes(q));
  const starts = (c: Chip) => (c.label.toLowerCase().startsWith(q) ? 0 : 1);
  return hits
    .map((c, i) => ({ c, i }))
    .sort((x, y) => starts(x.c) - starts(y.c) || x.i - y.i)
    .slice(0, MAX_SUGGESTIONS)
    .map((x) => x.c);
}

/** The text with the "@query" at `start` (as long as `query`) taken out, and where the caret goes. */
export function removeQuery(text: string, start: number, query: string): { text: string; caret: number } {
  let end = start + 1 + query.length;
  // Keep one space between the words around it.
  if (text[end] === " " && (start === 0 || text[start - 1] === " ")) end += 1;
  return { text: text.slice(0, start) + text.slice(end), caret: start };
}

/** The request body for a message: images as images when the agent takes them, the rest as references. */
export function promptBody(text: string, chips: readonly Chip[], imagePrompts: boolean): { text: string; images: string[]; mentions: Mention[] } {
  const images: string[] = [];
  const mentions: Mention[] = [];
  for (const chip of chips) {
    if (chip.kind === "cut") mentions.push({ kind: "cut", id: chip.id });
    else if (chip.kind === "gap") mentions.push({ kind: "gap", after: chip.after, before: chip.before });
    else if (chip.kind === "timeline") mentions.push({ kind: "timeline", index: chip.index });
    else if (chip.kind === "image" && imagePrompts) images.push(chip.path);
    else mentions.push({ kind: "file", path: chip.path });
  }
  return { text, images, mentions };
}

export function chipIcon(chip: Chip): string {
  switch (chip.kind) {
    case "cut":
      return "▣";
    case "gap":
      return "⇢";
    case "timeline":
      return "▭";
    case "image":
      return "🖼";
    default:
      return "📁";
  }
}
