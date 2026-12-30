/** Restores and remembers the open project's workspace and gap; see `resume-model.ts`. */
import { useEffect, useEffectEvent, useRef } from "react";
import { type ProjectView, useSetting, useSettings } from "../core/queries.ts";
import { type Workspace, useUi } from "../state/ui.ts";
import { PROJECT_VIEWS_KEY, type ProjectViews, type ResumeView, gapBesideChoice, isProjectViews, rememberView, restoredGap, sameView, viewFor } from "./resume-model.ts";

/**
 * Restores the open project's remembered workspace and gap once per opening, then remembers every
 * change. What the user chose or did in this opening before the settings arrived (`viewSettled`) wins: that view stays
 * and becomes the remembered one. An untitled project saved under a new folder (Save as) keeps its view. A project without a gap stays in Arrange (`useProjectImports`); a remembered gap that is gone
 * falls back to Fill's first gap (`resolveActiveGap`).
 */
export function useResumeView(project: ProjectView | null): void {
  const [views, setViews] = useSetting<ProjectViews>(PROJECT_VIEWS_KEY, {}, isProjectViews);
  const loaded = useSettings().data !== undefined;
  const folder = project?.folder ?? null;
  const opening = project?.opening;
  const canResume = project !== null && project.project.cuts.length >= 2;
  /** The folder whose view was restored: changes are remembered only after that. */
  const restored = useRef<string | null>(null);
  /** The untitled project open before this one: after Save as, its view carries over. */
  const untitledBefore = useRef<string | null>(null);

  const remember = useEffectEvent((workspace: Workspace, activeGap: [string, string] | null) => {
    if (folder === null || restored.current !== folder) return;
    const previous = viewFor(views, folder);
    const next: ResumeView = { workspace, gap: activeGap ?? previous?.gap ?? null };
    if (!sameView(previous, next)) setViews(rememberView(views, folder, next));
  });
  useEffect(() => {
    if (folder === null) {
      restored.current = null;
      untitledBefore.current = null;
      return;
    }
    if (!loaded) return;
    const ui = useUi.getState();
    if (restored.current === folder) return ui.settleView(); // opened again: the workspace on screen is the remembered one
    restored.current = folder;
    const carried = untitledBefore.current !== null ? viewFor(views, untitledBefore.current) : null;
    untitledBefore.current = project?.untitled ? folder : null;
    const saved = viewFor(views, folder) ?? carried;
    if (!saved) {
      // A project seen for the first time starts with the view on screen.
      ui.settleView();
      remember(ui.workspace, ui.activeGap);
      return;
    }
    if (ui.viewSettled) {
      if (saved.workspace !== ui.workspace) console.info(`resume: ${ui.workspace} stays, not the remembered ${saved.workspace}: the user was first`);
      const activeGap = gapBesideChoice(saved.gap, ui.workspace, ui.activeGap);
      // The subscription below remembers a change of the gap.
      if (activeGap !== ui.activeGap) useUi.setState({ activeGap });
      else remember(ui.workspace, activeGap ?? saved.gap);
      return;
    }
    if (!canResume) return ui.settleView();
    const activeGap = restoredGap(saved.gap, ui.activeGap);
    // One update, so the subscription below remembers it once.
    useUi.setState({ workspace: saved.workspace, activeGap, viewSettled: true });
    if (saved === carried && saved.workspace === ui.workspace && activeGap === ui.activeGap) remember(saved.workspace, saved.gap);
    // Only when another project opens; `views` changes with every remembered step.
  }, [opening, folder, loaded]);

  useEffect(
    () =>
      useUi.subscribe((s, p) => {
        if (s.workspace !== p.workspace || s.activeGap !== p.activeGap) remember(s.workspace, s.activeGap);
      }),
    [],
  );
}
