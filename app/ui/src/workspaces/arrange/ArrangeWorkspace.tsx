import { useEffect, useMemo, useRef, useState } from "react";
import { type Page, type ProjectView, useOpeningNow, useProjectActions, useSetting } from "../../core/queries.ts";
import { getShell } from "../../shell/index.ts";
import { useUi } from "../../state/ui.ts";
import { activeGapList, firstUnfilledGap } from "../fill/model.ts";
import { CutGrid } from "./CutGrid.tsx";
import { removalToNotice, removedText, useCutUndoState } from "./cutUndo.ts";
import { THUMB_SIZES, type ThumbSize, isThumbSize, prune } from "./grid.ts";
import { IMAGE_EXTENSIONS } from "./importPaths.ts";
import { canUndo, importedText, skippedText } from "./importNotice.ts";
import { importProgressText, useImport, useImportState } from "./imports.ts";
import { PageSplitView } from "./PageSplitView.tsx";
import { PreprocessPanel } from "./PreprocessPanel.tsx";
import { dismissStepErrors, stepErrorsIn, useStepErrors } from "./stepErrors.ts";
import { Thumb } from "./Thumb.tsx";
import { useRunCutStep } from "./useCutUndo.ts";

function findCutPage(pages: readonly Page[], cutId: string): { page: Page; splitIndex: number } | null {
  for (const page of pages) {
    const splitIndex = page.splits.findIndex((s) => s.cutId === cutId);
    if (splitIndex >= 0) return { page, splitIndex };
  }
  return null;
}

/** Arrange workspace (FR-1, FR-2, FR-3, FR-5): every cut in a large grid, plus page-view split editing. */
export function ArrangeWorkspace({ project }: { project: ProjectView }) {
  const cuts = project.project.cuts;
  const pages = project.project.pages;
  const actions = useProjectActions();
  const openingNow = useOpeningNow();
  const [size, setSize] = useSetting<ThumbSize>("ui.arrange.thumbSize", "medium", isThumbSize);
  const selection = useUi((s) => s.selection);
  const setSelection = useUi((s) => s.setSelection);
  const arrangePageId = useUi((s) => s.arrangePageId);
  const arrangeSplitIndex = useUi((s) => s.arrangeSplitIndex);
  const openPageView = useUi((s) => s.openPageView);
  const closePageView = useUi((s) => s.closePageView);
  // "Fill gaps →": to Fill, on the first gap with nothing chosen yet.
  const fillGaps = () => {
    const gap = firstUnfilledGap(activeGapList(project));
    if (!gap) return;
    useUi.setState({ workspace: "fill", activeGap: [gap.after.id, gap.before.id] });
  };
  const [autoSegmentPageId, setAutoSegmentPageId] = useState<string | null>(null);
  const order = useMemo(() => cuts.map((c) => c.id), [cuts]);

  // Forget selected cuts that no longer exist.
  useEffect(() => {
    const next = prune(selection, order);
    if (next !== selection) setSelection(next);
  }, [order, selection, setSelection]);

  const activePage = useMemo(() => (arrangePageId ? pages.find((p) => p.id === arrangePageId) ?? null : null), [arrangePageId, pages]);

  const { choose } = useImport();
  const importing = useImportState((s) => s.importing);
  const importProgress = useImportState((s) => s.progress);
  const storyboard = useImportState((s) => s.storyboard);
  const dismissStoryboard = useImportState((s) => s.dismissStoryboard);
  const importError = useImportState((s) => s.error);
  const stepError = useStepErrors((s) => stepErrorsIn(s.errors, project.opening));
  const tooMany = useImportState((s) => s.tooMany);
  const dismissTooMany = useImportState((s) => s.dismissTooMany);
  const notice = useImportState((s) => s.notice);
  const dismissNotice = useImportState((s) => s.dismissNotice);
  const runCutStep = useRunCutStep(project);
  const undoProblem = useCutUndoState((s) => s.problem);
  const undoDone = useCutUndoState((s) => s.done);
  // Cuts that an Undo brought back are selected once they are drawn: before, `prune` would drop them again.
  const selectedDone = useRef(undoDone);
  useEffect(() => {
    if (!undoDone || undoDone === selectedDone.current || !undoDone.back.every((id) => order.includes(id))) return;
    selectedDone.current = undoDone;
    if (undoDone.back.length > 0) setSelection({ ids: new Set(undoDone.back), anchor: undoDone.back[0]! });
  }, [undoDone, order, setSelection]);
  const removal = removalToNotice(project, useCutUndoState((s) => s.dismissed));
  const dismissRemoval = useCutUndoState((s) => s.dismiss);
  const [undoingRemoval, setUndoingRemoval] = useState<string | null>(null);
  /** The Undo of the notice: of its own removal only, so a second click never takes back the change before it. */
  const undoRemoval = async (step: string) => {
    setUndoingRemoval(step);
    await runCutStep("undo", step);
    setUndoingRemoval((current) => (current === step ? null : current));
  };
  // The notice whose Undo is under way: only its own button waits, never a later project's.
  const [undoing, setUndoing] = useState<typeof notice>(null);
  // Undo an import: remove its cuts and bring back the blank cut it replaced. The core refuses it
  // once the project has changed since; the button is gone by then anyway. The answer acts only on the
  // notice and the opening it was asked for: a late answer from another project leaves the notice of the
  // project shown now alone.
  const undoImport = async () => {
    const target = notice;
    const undo = target?.undo;
    if (!target || !undo) return;
    const { opening } = project;
    const stillShown = () => openingNow() === opening;
    setUndoing(target);
    try {
      await actions.undoImport.mutateAsync({ ids: undo.ids, restoreBlank: undo.restoreBlank, revision: undo.revision, opening });
      if (!stillShown()) {
        console.info("arrange: an import was undone in a project no longer shown; its answer is ignored");
        return;
      }
      useImportState.setState((s) => (s.notice === target ? { notice: null, tooMany: null } : {}));
    } catch (e) {
      if (!stillShown()) {
        console.info("arrange: an Undo for a project no longer shown failed; its answer is ignored");
        return;
      }
      const message = e instanceof Error ? e.message : String(e);
      useImportState.setState((s) =>
        s.notice === target ? { error: `Could not undo the import: ${message}`, notice: { ...target, undo: null } } : {},
      );
    } finally {
      setUndoing((current) => (current === target ? null : current));
    }
  };

  const splitPage = async () => {
    const opening = project.opening; // the page is split into this opening, whatever opens meanwhile
    const shell = getShell();
    const { paths } = await shell.invoke("dialog.open", {
      kind: "file",
      multiple: false,
      title: "Choose a page image to split",
      filters: [{ name: "Images", extensions: [...IMAGE_EXTENSIONS] }],
    });
    const filePath = paths[0];
    if (!filePath) return;
    if (openingNow() !== opening) {
      console.info("arrange: the project changed while the page picker was open; not imported");
      return;
    }
    const res = await actions.importPage.mutateAsync({ path: filePath, opening }).catch(() => undefined);
    if (!res || openingNow() !== opening) return; // a late answer does not open a page of another project
    setAutoSegmentPageId(res.page.id);
    openPageView(res.page.id, null, "app"); // the user may be splitting another page by now
  };

  if (activePage) {
    return (
      <PageSplitView
        project={project}
        page={activePage}
        pages={pages}
        initialSplitIndex={arrangeSplitIndex}
        autoSegment={autoSegmentPageId === activePage.id}
        onAutoSegmentConsumed={() => setAutoSegmentPageId(null)}
        onSelectPage={(pageId) => openPageView(pageId, null)}
        onBack={closePageView}
      />
    );
  }

  const selectedIds = order.filter((id) => selection.ids.has(id));
  const removeCuts = (ids: string[]) => {
    if (ids.length === 0) return;
    // No question first: the notice offers Undo. The source files stay; only the project forgets the cuts (with their
    // gaps and timeline items).
    actions.remove.mutate({ ids, opening: project.opening });
  };
  const error =
    importError ?? (undoProblem?.opening === project.opening && undoProblem.revision === project.revision ? undoProblem.text : null)
    ?? (actions.importPage.error ?? actions.move.error ?? actions.remove.error ?? actions.duplicate.error)?.message;

  return (
    <div className="arrange">
      <div className="arrange-main">
        <div className="toolbar">
          <span className="label" data-testid="cut-count">
            {cuts.length} {cuts.length === 1 ? "cut" : "cuts"}
          </span>
          <span className="hint muted" data-testid="arrange-hint">
            Drag or {navigator.platform.includes("Mac") ? "⌥" : "Alt"} + arrow keys to reorder · Shift / {navigator.platform.includes("Mac") ? "⌘" : "Ctrl"} to select several
          </span>
          <span className="spacer" />
          <span className="label">Import</span>
          <button type="button" data-testid="import-files" disabled={importing} onClick={() => void choose("files", project.opening)}>
            Files…
          </button>
          <button type="button" data-testid="import-folder" disabled={importing} onClick={() => void choose("folder", project.opening)}>
            Folder…
          </button>
          <button type="button" data-testid="import-zip" disabled={importing} onClick={() => void choose("zip", project.opening)}>
            Zip…
          </button>
          <button
            type="button"
            data-testid="import-storyboard"
            title="A storyboard JSON file, with the inbetween_plan.json beside it"
            disabled={importing}
            onClick={() => void choose("storyboard", project.opening)}
          >
            Storyboard…
          </button>
          <button type="button" data-testid="split-pages" onClick={() => void splitPage()}>
            Split pages…
          </button>
          {pages.length > 0 ? (
            <button type="button" data-testid="open-page-view" onClick={() => openPageView(pages[0]!.id, null)}>
              Pages ({pages.length})
            </button>
          ) : null}
          <label className="size">
            Size
            <select value={size} data-testid="thumb-size" onChange={(e) => isThumbSize(e.target.value) && setSize(e.target.value)}>
              {(Object.keys(THUMB_SIZES) as ThumbSize[]).map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          </label>
          <button type="button" className="primary" data-testid="fill-gaps" disabled={cuts.length < 2} onClick={fillGaps}>
            Fill gaps →
          </button>
        </div>
        {importing ? (
          <div className="banner" role="status" data-testid="import-progress">
            <p>{importProgressText(importProgress)}</p>
          </div>
        ) : null}
        {error ? <p className="error banner">{error}</p> : null}
        {stepError ? (
          <p className="error banner" data-testid="step-error">
            {stepError}{" "}
            <button type="button" data-testid="step-error-dismiss" onClick={() => dismissStepErrors(project.opening)}>
              Dismiss
            </button>
          </p>
        ) : null}
        {removal ? (
          <div className="banner" role="status" data-testid="removal-notice">
            <p>
              {removedText(removal)}{" "}
              <button type="button" data-testid="removal-undo" disabled={undoingRemoval === removal.step} onClick={() => void undoRemoval(removal.step)}>
                Undo
              </button>{" "}
              <button type="button" data-testid="removal-dismiss" onClick={() => dismissRemoval(removal.step)}>
                Dismiss
              </button>
            </p>
          </div>
        ) : null}
        {notice ? (
          <div className="banner" role="status" data-testid="import-notice">
            <p>
              <span data-testid="import-notice-text">{importedText(notice)}</span>{" "}
              {canUndo(notice, project) ? (
                <button type="button" data-testid="import-undo" disabled={undoing === notice} onClick={() => void undoImport()}>
                  Undo
                </button>
              ) : null}{" "}
              <button type="button" data-testid="import-notice-dismiss" onClick={dismissNotice}>
                Dismiss
              </button>
            </p>
            {notice.skipped.length > 0 ? (
              <details className="error" data-testid="import-skipped">
                <summary>
                  {skippedText(notice.skipped)} <span className="muted">Details</span>
                </summary>
                <ul>
                  {notice.skipped.map((s, i) => (
                    <li key={`${i}:${s.name}`}>
                      {s.name} — {s.reason}
                    </li>
                  ))}
                </ul>
              </details>
            ) : null}
          </div>
        ) : null}
        {tooMany ? (
          <div className="banner" role="status" data-testid="too-many-cuts">
            <p>
              This project now has {tooMany.count} cuts, more than {tooMany.limit}. The import worked, but a project this large
              may be slow; consider splitting the work into several projects.{" "}
              <button type="button" data-testid="too-many-cuts-dismiss" onClick={dismissTooMany}>
                Dismiss
              </button>
            </p>
          </div>
        ) : null}
        {storyboard ? (
          <div className="banner" data-testid="storyboard-summary">
            <p>
              Imported storyboard “{storyboard.jobId}”: {storyboard.cuts} cuts, {storyboard.prompts} gap prompts from the plan.{" "}
              <button type="button" onClick={dismissStoryboard}>
                Dismiss
              </button>
            </p>
            {storyboard.notes.length > 0 ? (
              <ul className="muted">
                {storyboard.notes.map((note) => (
                  <li key={note}>{note}</li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}
        {cuts.length === 0 ? (
          <div className="empty-state" data-testid="no-cuts">
            <p>No cuts yet. Import images, a folder, a zip or a storyboard, split a page, or drop files here.</p>
          </div>
        ) : (
          <CutGrid cuts={cuts} size={size} onMove={(ids, index) => actions.move.mutate({ ids, index, opening: project.opening })} onDelete={removeCuts} done={undoDone} />
        )}
      </div>
      <aside className="side" data-testid="selected-panel">
        <SelectedPanel
          project={project}
          ids={selectedIds}
          onDuplicate={() => actions.duplicate.mutate({ ids: selectedIds, opening: project.opening })}
          onDelete={() => removeCuts(selectedIds)}
          onEditSplit={(pageId, splitIndex) => openPageView(pageId, splitIndex)}
        />
      </aside>
    </div>
  );
}

function SelectedPanel(props: {
  project: ProjectView;
  ids: string[];
  onDuplicate(): void;
  onDelete(): void;
  onEditSplit(pageId: string, splitIndex: number): void;
}) {
  const { project, ids, onDuplicate, onDelete, onEditSplit } = props;
  const [sourcePreviewCutId, setSourcePreviewCutId] = useState<string | null>(null);
  if (ids.length === 0) return <p className="muted">Select a cut to see it here.</p>;
  const cut = ids.length === 1 ? project.project.cuts.find((c) => c.id === ids[0]) : undefined;
  const owner = cut ? findCutPage(project.project.pages, cut.id) : null;
  const showSource = cut !== undefined && cut.derived !== null && sourcePreviewCutId === cut.id;
  const showingDerived = cut !== undefined && cut.derived !== null && !showSource;
  return (
    <>
      <h3>{cut ? `Selected cut — ${cut.name ?? cut.id}` : `${ids.length} cuts selected`}</h3>
      {cut ? (
        <>
          <div className="preview" data-testid="selected-preview">
            <Thumb cutId={cut.id} cssWidth={260} derived={showingDerived} revision={cut.derived} />
            <span className="preview-mode" data-testid="preview-mode">
              {showingDerived ? "Result (derived)" : "Source (original)"}
            </span>
          </div>
          <dl className="facts">
            <dt>Source</dt>
            <dd>{cut.src}</dd>
            {cut.derived ? (
              <>
                <dt>Derived</dt>
                <dd>{cut.derived}</dd>
              </>
            ) : null}
            {owner ? (
              <>
                <dt>Page</dt>
                <dd>{owner.page.name ?? owner.page.id}</dd>
              </>
            ) : null}
          </dl>
          <PreprocessPanel
            cut={cut}
            showSource={showSource}
            onToggleSource={() => setSourcePreviewCutId((prev) => (prev === cut.id ? null : cut.id))}
          />
        </>
      ) : null}
      <div className="row">
        <button type="button" data-testid="duplicate" onClick={onDuplicate}>
          Duplicate
        </button>
        <button type="button" data-testid="delete" onClick={onDelete}>
          Remove
        </button>
        {owner ? (
          <button
            type="button"
            data-testid="edit-split"
            onClick={() => onEditSplit(owner.page.id, owner.splitIndex)}
          >
            Edit split…
          </button>
        ) : null}
      </div>
    </>
  );
}
