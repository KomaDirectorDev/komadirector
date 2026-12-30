/**
 * Importing cuts from any workspace (FR-1, FR-5): the Import buttons of Arrange and of Fill's empty
 * state, and files dropped on the window whichever workspace is shown. What the last import reported
 * (its error, a storyboard's summary, the soft limit of cuts, the imported count with skipped files and
 * Undo) is shared, so Arrange shows it whoever started the import.
 */
import { useEffect, useEffectEvent, useLayoutEffect } from "react";
import { type ProjectView, useOpeningNow, useProjectActions } from "../../core/queries.ts";
import { currentDropZone } from "../../frame/dropZone.ts";
import { getShell } from "../../shell/index.ts";
import { useUi } from "../../state/ui.ts";
import { addToNotice } from "./importNotice.ts";
import { IMAGE_EXTENSIONS, type ImportRequest, importRequests } from "./importPaths.ts";
import {
  type ImportProgress,
  type StoryboardSummary,
  type TooManyCuts,
  importProgressText,
  noteCutCount,
  useImportState,
} from "./importState.ts";

export {
  type ImportProgress,
  type StoryboardSummary,
  type TooManyCuts,
  importProgressText,
  noteCutCount,
  useImportState,
};

export type ImportKind = "files" | "folder" | "zip" | "storyboard";

/** A project needs two cuts before Fill has a gap to show. */
const hasGap = (project: ProjectView): boolean => project.project.cuts.length >= 2;

/** Runs import requests and asks the user for paths with the shell's open dialog. */
export function useImport() {
  const actions = useProjectActions();
  const openingNow = useOpeningNow();
  /**
   * `opening`: the project opening the user chose the import in, captured before any dialog; the
   * core refuses the import (409) if another project was opened meanwhile. The loop stops once another
   * opening is shown, and a late answer is not reported over the next project.
   */
  const run = async (requests: ImportRequest[], opening: string) => {
    if (requests.length === 0 || useImportState.getState().importing) return;
    useImportState.setState({ importing: true, progress: null, error: null, notice: null });
    try {
      for (const body of requests) {
        if (openingNow() !== opening) {
          console.info("import: the project changed; the remaining imports are not run");
          break;
        }
        try {
          if ("storyboard" in body) {
            // The in-between plan next to the storyboard comes along; the core finds the panel images.
            const result = await actions.importStoryboard.mutateAsync({ storyboard: body.storyboard, opening });
            if (openingNow() !== opening) break;
            useImportState.setState({
              storyboard: { jobId: result.jobId, cuts: result.cuts.length, prompts: result.prompts, notes: result.notes },
            });
            noteCutCount(result.project);
          } else {
            const result = await actions.importCuts.mutateAsync({ ...body, opening });
            if (openingNow() !== opening) break;
            useImportState.setState((s) => ({ notice: addToNotice(s.notice, body, result) }));
            noteCutCount(result.project);
          }
        } catch (error) {
          if (openingNow() !== opening) break;
          useImportState.setState({ error: error instanceof Error ? error.message : String(error) });
        }
      }
    } finally {
      useImportState.setState({ importing: false, progress: null });
    }
  };
  const choose = async (kind: ImportKind, opening: string) => {
    if (useImportState.getState().importing) return;
    const shell = getShell();
    if (kind === "storyboard") {
      const { paths } = await shell.invoke("dialog.open", {
        kind: "file",
        multiple: false,
        title: "Import a storyboard.json (with its inbetween_plan.json)",
        filters: [{ name: "Storyboard", extensions: ["json"] }],
      });
      await run(paths.map((p) => ({ storyboard: p })), opening);
      return;
    }
    const { paths } =
      kind === "folder"
        ? await shell.invoke("dialog.open", { kind: "directory", title: "Import a folder of images" })
        : await shell.invoke("dialog.open", {
            kind: "file",
            multiple: kind === "files",
            title: kind === "files" ? "Import images" : "Import a zip of images",
            filters: kind === "files" ? [{ name: "Images", extensions: [...IMAGE_EXTENSIONS] }] : [{ name: "Zip", extensions: ["zip"] }],
          });
    if (paths.length === 0) return;
    await run(kind === "files" ? [{ files: paths }] : paths.map((p) => (kind === "zip" ? { zip: p } : { folder: p })), opening);
  };
  return { run, choose };
}

/**
 * For the open project, whatever the workspace: a project that opens without a gap (new, untitled or
 * only the blank cut) opens in Arrange, and files dropped on the window are imported as cuts. A drop
 * switches to Arrange so the user sees where the cuts went, unless Fill already has gaps to show them in.
 * Drops on a panel that takes them itself (images attached to an assistant message) are left alone.
 */
export function useProjectImports(project: ProjectView | null): void {
  const { run } = useImport();
  // A new opening, also of the same folder: the last import's notice and Undo belong to the old one.
  // Save as keeps the opening, and with it the notice.
  const opening = project?.opening;
  const opensWithoutGap = project !== null && !hasGap(project);
  useLayoutEffect(() => {
    useImportState.setState({ error: null, storyboard: null, tooMany: null, notice: null, progress: null });
    if (opensWithoutGap) useUi.getState().setWorkspace("arrange", "app");
    // Only when another project opens: later changes to the cuts leave the workspace to the user.
  }, [opening]);
  const onDrop = useEffectEvent((paths: string[]) => {
    if (!project || useImportState.getState().importing) return;
    const ui = useUi.getState();
    ui.settleView(); // the user sees where the cuts went, also when the remembered view arrives only now
    if (ui.workspace !== "arrange" && !(ui.workspace === "fill" && hasGap(project))) ui.setWorkspace("arrange", "app");
    void run(importRequests(paths), project.opening);
  });
  useEffect(() => getShell().listen("file.drop", ({ paths }) => currentDropZone() === null && onDrop(paths)), []);
}
