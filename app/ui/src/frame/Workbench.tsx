import { useQueryClient } from "@tanstack/react-query";
import { type SyntheticEvent, useEffect, useEffectEvent, useLayoutEffect, useRef } from "react";
import { AssistantDock } from "../assistant/AssistantDock.tsx";
import { useAssistantDraftStore } from "../assistant/draft.ts";
import { isDockShortcut } from "../assistant/model.ts";
import { AssistantDraftKeeper } from "../assistant/useAssistantDraft.ts";
import { useDock } from "../assistant/useDock.ts";
import { useCoreClient } from "../core/CoreContext.tsx";
import { coreKey } from "../core/coreLaunch.ts";
import { openingOf, projectScreen } from "../core/projectScope.ts";
import { useCoreEvents, useKeptUntitled, useProject } from "../core/queries.ts";
import type { CoreConnection } from "../core/useCore.ts";
import { JobDrawer } from "../jobs/JobDrawer.tsx";
import { PluginPanel } from "../plugins/PluginPanel.tsx";
import { PluginTrustDialog } from "../plugins/PluginTrustDialog.tsx";
import { useOnlinePluginHealth } from "../plugins/useOnlinePluginHealth.ts";
import { useUi } from "../state/ui.ts";
import { ArrangeWorkspace } from "../workspaces/arrange/ArrangeWorkspace.tsx";
import { useProjectImports } from "../workspaces/arrange/imports.ts";
import { useSegmentRuns } from "../workspaces/arrange/segmentRuns.ts";
import { FillWorkspace } from "../workspaces/fill/FillWorkspace.tsx";
import { watchOutsideTexts } from "../workspaces/fill/outsideTexts.ts";
import { TimelineWorkspace } from "../workspaces/timeline/TimelineWorkspace.tsx";
import { CloseUntitledDialog } from "./CloseUntitledDialog.tsx";
import { useDiscardWarning } from "./discardWarning.ts";
import { KeptUntitledNotice } from "./KeptUntitled.tsx";
import { NoProject } from "./NoProject.tsx";
import { SwitchWithJobsDialog } from "./SwitchWithJobsDialog.tsx";
import { TopBar, projectName } from "./TopBar.tsx";
import { useProjectCommands } from "./projectCommands.ts";
import { useResumeView } from "./resume.ts";
import { saveAsProgressText, useSaveAsState } from "./saveAsState.ts";
import { isUserAction } from "./userAction.ts";

/** Everything below a ready core: top bar, the current workspace, the drawer beside it and the assistant dock. */
export function Workbench({ core }: { core: CoreConnection }) {
  useCoreEvents();
  // Here, not in Fill: a text the assistant saves can arrive while another workspace is on screen.
  const client = useCoreClient();
  const queryClient = useQueryClient();
  useEffect(() => watchOutsideTexts(queryClient, coreKey(client)), [client, queryClient]);
  useOnlinePluginHealth();
  const project = useProject();
  const workspace = useUi((s) => s.workspace);
  const drawer = useUi((s) => s.drawer);
  const closeDrawer = useUi((s) => s.closeDrawer);
  const trustDialogPluginId = useUi((s) => s.trustDialogPluginId);
  const closeTrustDialog = useUi((s) => s.closeTrustDialog);
  const current = project.data ?? null;
  const commands = useProjectCommands();
  const kept = useKeptUntitled();
  const saving = useSaveAsState((s) => s.saving);
  const saveProgress = useSaveAsState((s) => s.progress);
  const saveWarning = useSaveAsState((s) => s.warning);
  const discardWarning = useDiscardWarning((s) => s.warning);
  const opening = openingOf(project.data);
  const folder = project.data?.folder ?? null;
  const name = project.data ? projectName(project.data) : null;
  const dock = useDock();
  // Mod+Shift+A opens and closes the assistant dock from anywhere in the window.
  const onKey = useEffectEvent((event: KeyboardEvent) => {
    if (!isDockShortcut(event)) return;
    event.preventDefault();
    dock.toggle();
  });
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKey(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);
  // A new opening (New, Open, Create, Close, a reopen of the same folder) clears what the UI held for the
  // last one. Save as keeps the opening, so its stars, selection and export stay
  // whichever of its event or its answer arrives first.
  const prevOpening = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    const prev = prevOpening.current;
    if (opening === undefined) return;
    prevOpening.current = opening;
    if (prev !== undefined && prev !== opening) {
      console.info(`project: opening ${prev} replaced by ${opening}; clearing its UI state`);
      useUi.getState().resetProjectState();
      useSegmentRuns.getState().reset();
      useAssistantDraftStore.getState().reset();
    }
    // After the reset: a draft set aside when the core went away comes back only into its own project.
    useAssistantDraftStore.getState().showProject(folder, name);
  }, [opening, folder, name]);
  // The core went away (it died, or restarts): its next one shows a new workbench.
  useLayoutEffect(() => () => {
    useUi.getState().resetProjectState();
    useSegmentRuns.getState().reset();
    useAssistantDraftStore.getState().setAside();
  }, []);
  useProjectImports(current);
  useResumeView(current);
  // Whatever the user does in the workspace on screen, also typing without a choice of workspace, keeps it there: the
  // remembered view can arrive later. A press counts at once, so the workspace does not change under it. The others are
  // not captured: a key is judged by whether its handler took it, and settling before a field's own handler has the new
  // text would draw the field again and lose it.
  const onAction = ({ nativeEvent }: SyntheticEvent) => {
    if (current && isUserAction(nativeEvent)) useUi.getState().settleView();
  };
  const screen = projectScreen(project);
  let body;
  if (screen.body === "loading") body = <p className="muted pad">Loading…</p>;
  else if (screen.body === "error") body = <p className="error pad">{screen.failed?.message}</p>;
  else if (!current) body = <NoProject kept={kept} commands={commands} />;
  else if (workspace === "arrange") body = <ArrangeWorkspace project={current} />;
  // Keyed by opening so per-gap local state (unsaved prompts, drafts) never leaks into another project or
  // a new opening of the same folder; Save as keeps it.
  else if (workspace === "fill") body = <FillWorkspace key={current.opening} project={current} />;
  else body = <TimelineWorkspace key={current.opening} project={current} />;
  return (
    <div className="app">
      <AssistantDraftKeeper />
      <TopBar project={project.data} core={core} commands={commands} dock={dock} />
      {saving ? (
        <div className="banner row" role="status" data-testid="save-as-progress">
          <span>{saveAsProgressText(saveProgress)}</span>
        </div>
      ) : null}
      {saveWarning ? (
        <div className="banner row" role="status" data-testid="save-as-warning">
          <span>The project was saved. {saveWarning}</span>
          <button type="button" data-testid="dismiss-save-as-warning" onClick={() => useSaveAsState.setState({ warning: null })}>
            Dismiss
          </button>
        </div>
      ) : null}
      {discardWarning ? (
        <div className="banner row" role="status" data-testid="discard-warning">
          <span>{discardWarning}</span>
          <button type="button" data-testid="dismiss-discard-warning" onClick={() => useDiscardWarning.setState({ warning: null })}>
            Dismiss
          </button>
        </div>
      ) : null}
      {screen.body === "workspace" && screen.failed ? (
        <div className="banner row" role="alert" data-testid="project-read-error">
          <span className="error">The project could not be read again, so newer changes may be missing here. What you typed is kept. {screen.failed.message}</span>
          <button type="button" data-testid="project-read-again" disabled={project.isFetching} onClick={() => void project.refetch()}>
            Read again
          </button>
        </div>
      ) : null}
      {commands.error ? <p className="error pad" role="alert">{commands.error}</p> : null}
      {commands.notice ? (
        <div className="banner row save-notice" role={commands.notice.kind === "failed" ? "alert" : "status"} data-testid="save-notice" data-kind={commands.notice.kind}>
          <span className={commands.notice.kind === "failed" ? "error" : undefined}>{commands.notice.text}</span>
          <button type="button" data-testid="dismiss-save-notice" onClick={commands.dismissNotice}>
            Dismiss
          </button>
        </div>
      ) : null}
      {commands.notRun ? (
        <div className="banner row" role="status" data-testid="command-not-run">
          <span>{commands.notRun}</span>
          <button type="button" data-testid="dismiss-command-not-run" onClick={commands.dismissNotRun}>
            Dismiss
          </button>
        </div>
      ) : null}
      {current ? <KeptUntitledNotice query={kept} opening={current.opening} shown={current.folder} commands={commands} /> : null}
      {commands.pendingSwitch ? <SwitchWithJobsDialog pending={commands.pendingSwitch} onChoose={(proceed) => commands.finishSwitch(proceed)} /> : null}
      {commands.confirmingUntitled ? (
        <CloseUntitledDialog
          reason={commands.confirmingUntitled.reason}
          unapplied={commands.confirmingUntitled.unapplied}
          onChoose={(choice) => void commands.finishUntitled(choice)}
        />
      ) : null}
      {trustDialogPluginId ? <PluginTrustDialog key={trustDialogPluginId} pluginId={trustDialogPluginId} onClose={closeTrustDialog} /> : null}
      <div className="body">
        <main className="workspace" onPointerDownCapture={onAction} onKeyDown={onAction} onClick={onAction} onInput={onAction}>
          {body}
        </main>
        {drawer === "jobs" ? <JobDrawer onClose={closeDrawer} /> : null}
        {drawer === "plugins" ? <PluginPanel onClose={closeDrawer} /> : null}
        {dock.open ? <AssistantDock width={dock.width} onResize={dock.setWidth} onClose={() => dock.setOpen(false)} /> : null}
      </div>
    </div>
  );
}
