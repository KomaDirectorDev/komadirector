/** Restores and remembers the open project's workspace and gap; see `resume-model.ts`. */
import { useEffect, useEffectEvent, useRef } from "react";
import { type ProjectView, useSetting, useSettings } from "../core/queries.ts";
import { type Workspace, useUi } from "../state/ui.ts";
import { PROJECT_VIEWS_KEY, type ProjectViews, type ResumeView, gapBesideChoice, isProjectViews, rememberView, restoredGap, sameView, viewFor } from "./resume-model.ts";

/**
 * Restores the open project's remembered workspace and gap once per opening, then remembers every change.
 *
 * What the user chose or did in this opening before the settings arrived (`viewChosen`) wins: that view stays and becomes
 * the remembered one. When the settings cannot be read, the view on screen stays too, also when a later read works, but
 * it is remembered only once the user acts. Save as keeps the opening, so the copy gets the view of its source and never
 * that of a project that was in its folder before. A project without a gap stays in Arrange (`useProjectImports`); a
 * remembered gap that is gone falls back to Fill's first gap (`resolveActiveGap`).
 */
export function useResumeView(project: ProjectView | null): void {
  const [views, setViews] = useSetting<ProjectViews>(PROJECT_VIEWS_KEY, {}, isProjectViews);
  const settings = useSettings();
  const loaded = settings.data !== undefined;
  /** The read and its retry failed. */
  const unread = !loaded && settings.isError;
  const folder = project?.folder ?? null;
  const opening = project?.opening;
  const canResume = project !== null && project.project.cuts.length >= 2;
  /** The folder whose view was restored: changes are remembered only after that. */
  const restored = useRef<string | null>(null);
  /** The project this ran for last. */
  const shown = useRef<{ opening: string | undefined; folder: string } | null>(null);
  /** The folder the open project was copied from by Save as, until the copy has its view. */
  const copiedFrom = useRef<string | null>(null);
  /** The remembered view is not the one on screen, which nobody chose: the first choice is remembered even if it changes nothing. */
  const awaitsChoice = useRef(false);
  const viewChosen = useUi((s) => s.viewChosen);

  const store = (next: ResumeView) => {
    if (folder !== null && !sameView(viewFor(views, folder), next)) setViews(rememberView(views, folder, next));
  };
  const remember = useEffectEvent((workspace: Workspace, activeGap: [string, string] | null) => {
    if (folder === null || restored.current !== folder) return;
    store({ workspace, gap: activeGap ?? viewFor(views, folder)?.gap ?? null });
  });
  useEffect(() => {
    if (folder === null) {
      restored.current = null;
      shown.current = null;
      copiedFrom.current = null;
      return;
    }
    if (shown.current?.opening !== opening) copiedFrom.current = null;
    else if (shown.current && shown.current.folder !== folder) copiedFrom.current ??= shown.current.folder;
    shown.current = { opening, folder };
    awaitsChoice.current = false;
    const ui = useUi.getState();
    if (!loaded) {
      if (unread && !ui.viewSettled) {
        console.info(`resume: the settings could not be read; ${ui.workspace} stays`);
        ui.settleView("app");
      }
      return;
    }
    if (restored.current === folder) return ui.settleView("app"); // opened again: the workspace on screen is the remembered one
    const saved = viewFor(views, copiedFrom.current ?? folder);
    copiedFrom.current = null;
    const keeps = ui.viewSettled || !saved; // a project seen for the first time starts with the view on screen
    if (!keeps && !canResume) {
      restored.current = folder;
      return ui.settleView("app");
    }
    if (keeps && saved && saved.workspace !== ui.workspace) console.info(`resume: ${ui.workspace} stays, not the remembered ${saved.workspace}`);
    const workspace = keeps ? ui.workspace : saved.workspace;
    const activeGap = keeps ? gapBesideChoice(saved?.gap ?? null, workspace, ui.activeGap) : restoredGap(saved.gap, ui.activeGap);
    useUi.setState({ workspace, activeGap, viewSettled: true });
    // Only now: the subscription below would remember the change above without the gap of `saved`.
    restored.current = folder;
    // Kept only because the settings could not be read, the view on screen is nobody's choice.
    awaitsChoice.current = keeps && saved !== null && !ui.viewChosen;
    store(awaitsChoice.current && saved ? saved : { workspace, gap: activeGap ?? saved?.gap ?? null });
    // Only when another project opens or the settings arrive; `views` changes with every remembered step.
  }, [opening, folder, loaded, unread]);

  // After drawing, not in the subscription below: a choice of another workspace is made by then.
  useEffect(() => {
    if (!viewChosen || !awaitsChoice.current) return;
    awaitsChoice.current = false;
    const ui = useUi.getState();
    remember(ui.workspace, ui.activeGap);
  }, [viewChosen]);

  useEffect(
    () =>
      useUi.subscribe((s, p) => {
        if (s.workspace !== p.workspace || s.activeGap !== p.activeGap) remember(s.workspace, s.activeGap);
      }),
    [],
  );
}
