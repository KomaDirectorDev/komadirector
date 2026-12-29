/**
 * Export (FR-17): pure helpers for the Timeline workspace's export panel. The render itself
 * is a core job (`POST /timeline/export`); the UI only chooses the plugin, size, fps and settings.
 */

/** The default desktop render plugin. */
export const DEFAULT_RENDER_PLUGIN = "render.webcodecs";

export interface RenderSize {
  width: number;
  height: number;
}

/**
 * The plugin the panel starts with: the user's default render plugin (`plugins.default.render`)
 * when it is ready, else `render.webcodecs` when it is ready, else the first ready one.
 */
export function defaultRenderPlugin<P extends { id: string; role: string; unavailableReason: string | null }>(
  plugins: readonly P[],
  defaultId: string | null = null,
): P | undefined {
  const render = plugins.filter((p) => p.role === "render");
  const ready = render.filter((p) => p.unavailableReason === null);
  const chosen = defaultId ? ready.find((p) => p.id === defaultId) : undefined;
  return chosen ?? ready.find((p) => p.id === DEFAULT_RENDER_PLUGIN) ?? ready[0] ?? render[0];
}

/**
 * Output sizes offered: the project's size, then half and quarter of it (quick checks), each
 * rounded down to even numbers because 4:2:0 video needs them.
 */
export function sizeOptions(project: RenderSize): RenderSize[] {
  const even = (n: number) => Math.max(2, Math.floor(n / 2) * 2);
  const sizes = [1, 2, 4].map((d) => ({ width: even(project.width / d), height: even(project.height / d) }));
  return sizes.filter((s, i) => sizes.findIndex((o) => o.width === s.width && o.height === s.height) === i);
}

export const sizeLabel = ({ width, height }: RenderSize): string => `${width}×${height}`;

/** An output's absolute path from the project folder and the job's project-relative output. */
export function outputPath(folder: string, rel: string): string {
  const separator = folder.includes("\\") ? "\\" : "/";
  let end = folder.length;
  while (end > 0 && (folder[end - 1] === "/" || folder[end - 1] === "\\")) end--;
  return `${folder.slice(0, end)}${separator}${rel.split("/").join(separator)}`;
}

/** The last part of a path. */
export const fileName = (file: string): string => file.split(/[\\/]/).filter(Boolean).pop() ?? file;

/** The folder part of an absolute file path, in its own separator. */
export function parentFolder(file: string): string {
  const end = Math.max(file.lastIndexOf("/"), file.lastIndexOf("\\"));
  if (end < 0) return file;
  return file.slice(0, end === 0 || (end === 2 && file[1] === ":") ? end + 1 : end);
}

/** The rendered video's suffix, using the same last-dot rule as the core. */
export function videoExtension(output: string): string {
  const name = fileName(output);
  const dot = name.lastIndexOf(".");
  return dot > 0 && dot < name.length - 1 ? name.slice(dot) : "";
}

/** Suggest the last chosen name or the project name, with the finished render's extension. */
export function suggestedVideoName(folder: string, untitled: boolean, output: string, last: string | null): string {
  const name = last ? fileName(last) : untitled ? "video" : fileName(folder);
  const stem = last ? name.slice(0, name.length - videoExtension(last).length) : name;
  return stem + videoExtension(output);
}

/** Where each project last chose to save its video, for this window's session. */
const destinations = new Map<string, string>();

export const lastDestination = (projectFolder: string): string | null => destinations.get(projectFolder) ?? null;

export function rememberDestination(projectFolder: string, destination: string): void {
  destinations.set(projectFolder, destination);
}

/** Carry a remembered video destination across Save as when an untitled project moves. */
export function moveRememberedDestination(from: string, to: string): void {
  const saved = destinations.get(from);
  if (saved === undefined) return;
  destinations.delete(from);
  destinations.set(to, saved);
}

export type ExportJobState = "queued" | "running" | "succeeded" | "failed" | "cancelled";

/** The fields of a core job the Export panel reads, `saveError` included. */
export interface ExportJobLike {
  readonly id: string;
  readonly pluginId: string;
  readonly pluginVersion: string;
  readonly state: ExportJobState;
  readonly progress: number;
  readonly message: string;
  readonly cancelRequested: boolean;
  readonly error: string | null;
  readonly outputs: readonly string[];
  readonly cachedFrom: string | null;
  readonly elapsedSec: number | null;
  readonly retryOf?: string | null;
  /** Set when the render finished but its run record could not be saved. */
  readonly saveError?: string | null;
}

export interface ExportRunLike {
  readonly id: string;
  readonly pluginId: string;
  readonly pluginVersion: string;
  readonly role: string;
  readonly state: ExportJobState;
  readonly error: string | null;
  readonly outputs: readonly string[];
  readonly cachedFrom: string | null;
  readonly elapsedSec: number | null;
}

/** The render the Export panel shows: a job, or a run record once the job has left the queue. */
export interface ExportEntry {
  readonly id: string;
  readonly pluginId: string;
  readonly pluginVersion: string;
  readonly state: ExportJobState;
  readonly progress: number;
  readonly message: string;
  readonly cancelRequested: boolean;
  readonly error: string | null;
  readonly outputs: readonly string[];
  readonly cachedFrom: string | null;
  readonly elapsedSec: number | null;
  /** Set when the render finished but its run record could not be saved. */
  readonly saveError?: string | null;
}

function followRetries(jobs: readonly ExportJobLike[], startId: string): ExportJobLike | undefined {
  let id = startId;
  let found = jobs.find((j) => j.id === id);
  const seen = new Set<string>([id]);
  while (true) {
    const next = jobs.find((j) => j.retryOf === id && !seen.has(j.id));
    if (!next) break;
    seen.add(next.id);
    id = next.id;
    found = next;
  }
  return found;
}

function runToEntry(run: ExportRunLike): ExportEntry {
  return {
    id: run.id,
    pluginId: run.pluginId,
    pluginVersion: run.pluginVersion,
    state: run.state,
    progress: run.state === "succeeded" ? 1 : 0,
    message: "",
    cancelRequested: false,
    error: run.error,
    outputs: run.outputs,
    cachedFrom: run.cachedFrom,
    elapsedSec: run.elapsedSec,
  };
}

/**
 * The render the Export panel shows: the active or last job (following retries from Jobs),
 * or, once it leaves the in-memory queue (Clear finished, core restart, reopen), the matching
 * or newest succeeded render run record of the open project.
 */
export function resolveExportEntry(
  jobs: readonly ExportJobLike[],
  runs: readonly ExportRunLike[],
  exportJobId: string | null,
): ExportEntry | null {
  if (exportJobId !== null) {
    const job = followRetries(jobs, exportJobId);
    if (job) return job;
    const exact = runs.find(
      (r) => r.id === exportJobId && r.role === "render" && r.state === "succeeded" && r.outputs.length > 0,
    );
    if (exact) return runToEntry(exact);
  }
  for (let i = runs.length - 1; i >= 0; i--) {
    const run = runs[i]!;
    if (run.role === "render" && run.state === "succeeded" && run.outputs.length > 0) {
      return runToEntry(run);
    }
  }
  return null;
}
