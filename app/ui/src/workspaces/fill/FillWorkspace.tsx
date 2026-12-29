import { useLayoutEffect, useMemo, useState } from "react";
import { type ProjectView, useCandidateCleanup, useJobs, useShownOpening } from "../../core/queries.ts";
import { leaveForFlipbook, useUi } from "../../state/ui.ts";
import { importProgressText, useImport, useImportState } from "../arrange/imports.ts";
import { CutStrip } from "./CutStrip.tsx";
import { DroppedInputs } from "./DroppedInputs.tsx";
import { FillInspector } from "./FillInspector.tsx";
import { Flipbook } from "./Flipbook.tsx";
import { GapWorkbench } from "./GapWorkbench.tsx";
import { flipbookFrames } from "./flipbook-model.ts";
import { activeGapList, gapPositions, resolveShownGap } from "./model.ts";
import { usePromptFields } from "./promptFields.ts";
import "./fill.css";

function CandidateCleanup({ folder }: { folder: string }) {
  const cleanup = useCandidateCleanup(folder);
  // Changes name the opening rendered when the user acts.
  const opening = useShownOpening();
  return (
    <>
      <button type="button" onClick={() => cleanup.mutate({ opening })} disabled={cleanup.isPending}>
        Clean up unchosen candidates
      </button>
      {cleanup.data && <span role="status">{cleanup.data.message}</span>}
      {!!cleanup.data?.failedPaths?.length && (
        <span className="error" role="alert">Could not delete {cleanup.data.failedPaths.join(", ")}.</span>
      )}
      {cleanup.error && <span className="error" role="alert">{cleanup.error.message}</span>}
    </>
  );
}

/** Fill workspace: virtual cut+gap strip, A | candidate | B workbench, and inspector. */
export function FillWorkspace({ project }: { project: ProjectView }) {
  const cuts = project.project.cuts;
  const activeGap = useUi((s) => s.activeGap);
  const shownGap = useUi((s) => s.shownGap);
  const setShownGap = useUi((s) => s.setShownGap);
  const setWorkspace = useUi((s) => s.setWorkspace);
  const { choose } = useImport();
  const importing = useImportState((s) => s.importing);
  const importProgress = useImportState((s) => s.progress);
  const importError = useImportState((s) => s.error);
  const jobs = useJobs().data?.jobs ?? [];
  const [preview, setPreview] = useState<"gap" | "timeline" | null>(null);

  const gaps = useMemo(() => activeGapList(project), [project]);
  const { opening } = project;
  const current = useMemo(() => resolveShownGap(gaps, activeGap, shownGap, opening), [gaps, activeGap, shownGap, opening]);
  const after = current?.after.id;
  const before = current?.before.id;
  useLayoutEffect(() => {
    setShownGap(after !== undefined && before !== undefined ? { opening, choice: activeGap, gap: [after, before] } : null);
  }, [activeGap, after, before, opening, setShownGap]);
  // Only while Fill is on screen: coming back to it starts from the choice again.
  useLayoutEffect(() => () => setShownGap(null), [setShownGap]);
  // Here, not in the inspector: the mask editor in the workbench sends the same negative prompt.
  const prompts = usePromptFields(gaps, project);
  const frames = useMemo(
    () => preview && current ? flipbookFrames(project.project, preview === "gap" ? [current] : gaps) : [],
    [current, gaps, preview, project.project],
  );

  if (!current) {
    return (
      <section className="empty-state" data-testid="fill-empty">
        <DroppedInputs />
        <h2>Fill</h2>
        <p className="muted">Import at least 2 cuts, or drop images here, to create gaps to fill.</p>
        <div className="row" data-testid="fill-import">
          <button type="button" className="primary" data-testid="fill-import-files" disabled={importing} onClick={() => void choose("files", project.opening)}>
            Import images…
          </button>
          <button type="button" data-testid="fill-import-folder" disabled={importing} onClick={() => void choose("folder", project.opening)}>
            Folder…
          </button>
          <button type="button" data-testid="fill-import-zip" disabled={importing} onClick={() => void choose("zip", project.opening)}>
            Zip…
          </button>
          <button type="button" data-testid="fill-import-storyboard" disabled={importing} onClick={() => void choose("storyboard", project.opening)}>
            Storyboard…
          </button>
          <button type="button" onClick={() => setWorkspace("arrange")}>
            Open Arrange
          </button>
        </div>
        {importing ? (
          <p role="status" data-testid="import-progress">
            {importProgressText(importProgress)}
          </p>
        ) : null}
        {importError ? <p className="error" role="alert">{importError}</p> : null}
        <CandidateCleanup key={project.folder} folder={project.folder} />
      </section>
    );
  }

  return (
    <div className="fill-workspace" data-testid="fill-workspace">
      <CutStrip cuts={cuts} gaps={gaps} active={current} jobs={jobs} />
      <div className="fill-center">
        <DroppedInputs />
        <div className="flipbook-controls">
          <button type="button" aria-pressed={preview !== null} onClick={() => (preview ? setPreview(null) : leaveForFlipbook(() => setPreview("gap")))}>
            {preview ? "Back to gap" : "Flipbook"}
          </button>
          {preview && (
            <label>
              Playback scope{" "}
              <select value={preview} onChange={(event) => setPreview(event.target.value === "timeline" ? "timeline" : "gap")}>
                <option value="gap">Current gap</option>
                <option value="timeline">All keys</option>
              </select>
            </label>
          )}
          <CandidateCleanup key={project.folder} folder={project.folder} />
        </div>
        {preview ? (
          <section className="fill-workbench flipbook-workbench" aria-label="Key flipbook">
            <Flipbook key={preview === "gap" ? current.key : "timeline"} frames={frames} folder={project.folder} />
          </section>
        ) : <GapWorkbench pair={current} positions={gapPositions(project.project, current)} project={project} prompts={prompts} />}
      </div>
      {/* No key: the workspace is keyed by opening (Workbench), and Save as, which keeps it, must keep typed text. */}
      <FillInspector pair={current} allGaps={gaps} project={project.project} projectFolder={project.folder} prompts={prompts} />
    </div>
  );
}
