import { type useKeptUntitled, useSettings } from "../core/queries.ts";
import { KeptUntitledSection } from "./KeptUntitled.tsx";
import type { useProjectCommands } from "./projectCommands.ts";

/** Shown while no project is open: New, Open, the kept untitled projects and Recent. */
export function NoProject({ kept, commands }: { kept: ReturnType<typeof useKeptUntitled>; commands: ReturnType<typeof useProjectCommands> }) {
  const settings = useSettings();
  const recent = settings.data?.recentProjects ?? [];
  return (
    <section className="empty-state" data-testid="no-project">
      <h2>No project open</h2>
      <div className="row">
        <button type="button" className="primary" onClick={() => void commands.newProject()}>
          New project…
        </button>
        <button type="button" onClick={() => void commands.openProject()}>
          Open project…
        </button>
      </div>
      <KeptUntitledSection kept={kept} commands={commands} />
      {recent.length > 0 ? (
        <>
          <h3>Recent</h3>
          <ul className="recent">
            {recent.map((r) => (
              <li key={r.folder}>
                <button type="button" disabled={!r.exists} onClick={() => void commands.openFolder(r.folder)} title={r.folder}>
                  {r.folder}
                </button>
                {r.exists ? null : <span className="muted"> (missing)</span>}
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </section>
  );
}
