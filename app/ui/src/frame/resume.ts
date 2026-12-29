/** Restores and remembers the open project's workspace and gap; see `resume-model.ts`. */
import { useEffect, useEffectEvent, useRef } from "react";
import { type ProjectView, useSetting, useSettings } from "../core/queries.ts";
import { type Workspace, useUi } from "../state/ui.ts";
import { PROJECT_VIEWS_KEY, type ProjectViews, type ResumeView, isProjectViews, rememberView, restoredGap, sameView, viewFor } from "./resume-model.ts";

/**
 * Restores the open project's remembered workspace and gap once per opening, then remembers every
 * change. An untitled project saved under a new folder (Save as) keeps its view. A project without a gap stays in Arrange (`useProjectImports`); a remembered gap that is gone
 * falls back to Fill's first gap (`resolveActiveGap`).
 */
export function useResumeView(project: ProjectView | null): void {
  const [views, setViews] = useSetting<ProjectViews>(PROJECT_VIEWS_KEY, {}, isProjectViews);
  const loaded = useSettings().data !== undefined;
  const folder = project?.folder ?? null;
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
    if (!loaded || restored.current === folder) return;
    restored.current = folder;
    const carried = untitledBefore.current !== null ? viewFor(views, untitledBefore.current) : null;
    untitledBefore.current = project?.untitled ? folder : null;
    const saved = viewFor(views, folder) ?? carried;
    const ui = useUi.getState();
    if (!saved) {
      // A project seen for the first time starts with the view on screen.
      remember(ui.workspace, ui.activeGap);
      return;
    }
    if (!canResume) return;
    const activeGap = restoredGap(saved.gap, ui.activeGap);
    // One update, so the subscription below remembers it once.
    if (saved.workspace !== ui.workspace || activeGap !== ui.activeGap) useUi.setState({ workspace: saved.workspace, activeGap });
    else if (saved === carried) remember(saved.workspace, saved.gap);
    // Only when another project opens; `views` changes with every remembered step.
  }, [folder, loaded]);

  useEffect(
    () =>
      useUi.subscribe((s, p) => {
        if (s.workspace !== p.workspace || s.activeGap !== p.activeGap) remember(s.workspace, s.activeGap);
      }),
    [],
  );
}
