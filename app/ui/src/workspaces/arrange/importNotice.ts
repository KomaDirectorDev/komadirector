/**
 * The notice Arrange shows after an import: how many cuts came in and from where, whether they
 * replaced the new project's blank cut, which files were skipped and why, and what Undo takes back.
 */
import type { Schema } from "@komadirector/core-client";
import type { ImportRequest } from "./importPaths.ts";

export type SkippedFile = Schema<"SkippedFile">;

/** What Undo sends: the cuts to remove, and the project state it is valid for. */
export interface ImportUndo {
  ids: string[];
  restoreBlank: boolean;
  session: string;
  revision: number;
}

export interface ImportNotice {
  count: number;
  /** "ep01/", "pages.zip", "a.png"; null when the cuts came from several places. */
  source: string | null;
  replacedBlank: boolean;
  skipped: SkippedFile[];
  /** Null once Undo is no longer possible. */
  undo: ImportUndo | null;
}

/** What one import answered (the fields of `ImportResult` the notice needs). */
export interface ImportAnswer {
  cuts: readonly { id: string }[];
  skipped: readonly SkippedFile[];
  replacedBlank: boolean;
  project: { session: string; revision: number };
}

const baseName = (p: string): string => p.replace(/[\\/]+$/, "").split(/[\\/]/).pop() ?? p;

/** Where an import came from, as the notice names it. */
export function sourceLabel(body: Exclude<ImportRequest, { storyboard: string }>): string | null {
  if ("folder" in body) return `${baseName(body.folder)}/`;
  if ("zip" in body) return baseName(body.zip);
  return body.files.length === 1 ? baseName(body.files[0]!) : null;
}

/**
 * Adds one import's answer to the notice of the imports started together (one drop can be several
 * imports). Undo then takes back all of them, and only while the project is as the last one left it.
 */
export function addToNotice(
  notice: ImportNotice | null,
  body: Exclude<ImportRequest, { storyboard: string }>,
  answer: ImportAnswer,
): ImportNotice {
  const ids = answer.cuts.map((c) => c.id);
  const undo = (previous: ImportUndo | null | undefined): ImportUndo | null =>
    previous === null
      ? null
      : {
          ids: [...(previous?.ids ?? []), ...ids],
          restoreBlank: (previous?.restoreBlank ?? false) || answer.replacedBlank,
          session: answer.project.session,
          revision: answer.project.revision,
        };
  if (!notice) {
    return {
      count: ids.length,
      source: sourceLabel(body),
      replacedBlank: answer.replacedBlank,
      skipped: [...answer.skipped],
      undo: undo(undefined),
    };
  }
  return {
    count: notice.count + ids.length,
    source: null,
    replacedBlank: notice.replacedBlank || answer.replacedBlank,
    skipped: [...notice.skipped, ...answer.skipped],
    // A previous import of the same run that could not be undone keeps the whole run from being undone.
    undo: undo(notice.undo),
  };
}

/** Undo is offered only for the project exactly as the import left it. */
export function canUndo(notice: ImportNotice, shown: { session: string; revision: number }): boolean {
  return notice.undo !== null && notice.undo.session === shown.session && notice.undo.revision === shown.revision;
}

/** "Imported 12 cuts from ep01/ · the blank cut was replaced". */
export function importedText(notice: ImportNotice): string {
  const cuts = `${notice.count} ${notice.count === 1 ? "cut" : "cuts"}`;
  const from = notice.source ? ` from ${notice.source}` : "";
  return `Imported ${cuts}${from}${notice.replacedBlank ? " · the blank cut was replaced" : ""}`;
}

/** "2 files could not be read: notes.txt (not an image), c013.psd (unsupported image format)". */
export function skippedText(skipped: readonly SkippedFile[], shown = 3): string {
  const files = `${skipped.length} ${skipped.length === 1 ? "file" : "files"}`;
  const listed = skipped
    .slice(0, shown)
    .map((s) => `${s.name} (${s.reason})`)
    .join(", ");
  const more = skipped.length > shown ? `, and ${skipped.length - shown} more` : "";
  return `${files} could not be read: ${listed}${more}`;
}
