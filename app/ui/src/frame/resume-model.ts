/**
 * Coming back to a project where the user stopped; the hook is `resume.ts`. Launch reopens the
 * last saved project unless the app setting `project.reopenLast` is false (the core decides at launch);
 * for every project the UI remembers the workspace and the selected gap in the app setting
 * `ui.projectViews` and restores them when the project opens. Both live in the core's app settings,
 * never in web storage or `project.json`.
 */
import type { Workspace } from "../state/ui.ts";

/** Read by the core at launch: `false` starts on an untitled project instead of the last one. */
export const REOPEN_LAST_KEY = "project.reopenLast";
export const PROJECT_VIEWS_KEY = "ui.projectViews";
/** Projects whose view is remembered; the least recently used is forgotten first. */
export const MAX_PROJECT_VIEWS = 20;

export interface ResumeView {
  workspace: Workspace;
  /** The selected gap's cut ids (after, before), or null for Fill's first gap. */
  gap: [string, string] | null;
}
/** Remembered views by project folder, most recent first. */
export type ProjectViews = Record<string, unknown>;

const WORKSPACES: readonly Workspace[] = ["arrange", "fill", "timeline"];

export const isReopenLast = (v: unknown): v is boolean => typeof v === "boolean";

export function isProjectViews(v: unknown): v is ProjectViews {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

/** The remembered view of `folder`, or null when there is none or it is malformed. */
export function viewFor(views: ProjectViews, folder: string): ResumeView | null {
  const entry = views[folder];
  if (typeof entry !== "object" || entry === null) return null;
  const { workspace, gap } = entry as { workspace?: unknown; gap?: unknown };
  if (typeof workspace !== "string" || !(WORKSPACES as readonly string[]).includes(workspace)) return null;
  const validGap = Array.isArray(gap) && gap.length === 2 && gap.every((id) => typeof id === "string" && id.length > 0);
  return { workspace: workspace as Workspace, gap: validGap ? [gap[0] as string, gap[1] as string] : null };
}

export function sameView(a: ResumeView | null, b: ResumeView): boolean {
  return a !== null && a.workspace === b.workspace && a.gap?.[0] === b.gap?.[0] && a.gap?.[1] === b.gap?.[1];
}

/**
 * The gap to choose when `saved` is restored while `chosen` is the choice. The same gap keeps the array it has: another
 * array is a new choice, which would take the gap on screen in Fill away after Save as.
 */
export function restoredGap(saved: ResumeView["gap"], chosen: ResumeView["gap"]): ResumeView["gap"] {
  return saved === null || (saved[0] === chosen?.[0] && saved[1] === chosen[1]) ? chosen : saved;
}

/**
 * The gap to choose when the user chose or did something before `saved` arrived: their own, else the remembered one for
 * the next visit to Fill. With Fill on screen nothing changes: another gap would take a mask or a key offset away.
 */
export function gapBesideChoice(saved: ResumeView["gap"], workspace: Workspace, chosen: ResumeView["gap"]): ResumeView["gap"] {
  return workspace === "fill" ? chosen : (chosen ?? saved);
}

/** `views` with `folder` first and set to `view`, keeping at most `MAX_PROJECT_VIEWS` projects. */
export function rememberView(views: ProjectViews, folder: string, view: ResumeView): ProjectViews {
  const next: ProjectViews = { [folder]: view };
  for (const [key, value] of Object.entries(views)) {
    if (Object.keys(next).length >= MAX_PROJECT_VIEWS) break;
    if (key !== folder) next[key] = value;
  }
  return next;
}
