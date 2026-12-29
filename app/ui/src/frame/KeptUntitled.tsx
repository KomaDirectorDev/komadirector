import { useState } from "react";
import type { KeptUntitled, useKeptUntitled } from "../core/queries.ts";
import { keptLabel, keptNotice } from "./keptNotice.ts";
import type { useProjectCommands } from "./projectCommands.ts";

type Commands = ReturnType<typeof useProjectCommands>;
/** Read in `Workbench`, which stays through a switch, so the last list stays until the next one answers. */
type KeptQuery = ReturnType<typeof useKeptUntitled>;

/** Opens one of the kept projects. Their folders are app data: they are not shown to the user. */
function KeptList({ projects, commands }: { projects: KeptUntitled[]; commands: Commands }) {
  return (
    <ul className="recent kept-untitled" data-testid="kept-untitled-list">
      {projects.map((p) => (
        <li key={p.folder}>
          <button type="button" data-testid="open-kept-untitled" onClick={() => void commands.openFolder(p.folder)}>
            {keptLabel(p)}
          </button>
        </li>
      ))}
    </ul>
  );
}

/** The no-project screen's list of untitled projects with unsaved work; nothing when there are none. */
export function KeptUntitledSection({ kept, commands }: { kept: KeptQuery; commands: Commands }) {
  if (kept.error) return <p className="error">Unsaved projects could not be listed: {kept.error.message}</p>;
  if (!kept.data?.length) return null;
  return (
    <>
      <h3>Unsaved projects</h3>
      <KeptList projects={kept.data} commands={commands} />
    </>
  );
}

/**
 * Beside an open project: says that untitled projects with unsaved work are kept, and opens them.
 * Dismissed until another one is kept or the app starts again; the list opens only when asked for, so the
 * notice stays one line above the workspace, and a switch (another `opening`) closes it. The notice itself
 * stays through the switch: one that went and came back would move the workspace.
 */
export function KeptUntitledNotice({ query, opening, shown, commands }: { query: KeptQuery; opening: string; shown: string; commands: Commands }) {
  const [openIn, setOpenIn] = useState<string | null>(null);
  const open = openIn === opening;
  // The last list stands in until this opening's answer, and may still name the project now open.
  const kept = (query.data ?? []).filter((p) => p.folder !== shown);
  const { reopenFolder, folders } = keptNotice(kept, commands.shelvedUntitled, shown);
  if (!folders.some((folder) => !commands.dismissedKept.includes(folder))) return null;
  return (
    <div className="banner" data-testid="shelved-untitled-notice">
      <div className="row">
        <span role="status">
          {folders.length === 1 ? 'An unsaved "Untitled" project is kept in the app.' : `${folders.length} unsaved "Untitled" projects are kept in the app.`}
        </span>
        {reopenFolder ? (
          <button type="button" data-testid="reopen-shelved-untitled" onClick={() => void commands.openFolder(reopenFolder)}>
            {folders.length === 1 ? "Reopen Untitled" : "Reopen the last one"}
          </button>
        ) : null}
        {folders.length > 1 && kept.length > 0 ? (
          <button type="button" aria-expanded={open} data-testid="show-kept-untitled" onClick={() => setOpenIn(open ? null : opening)}>
            {open ? "Hide list" : "Show list"}
          </button>
        ) : null}
        <button type="button" data-testid="dismiss-shelved-untitled" onClick={() => commands.dismissKept(folders)}>
          Dismiss
        </button>
      </div>
      {open ? <KeptList projects={kept} commands={commands} /> : null}
    </div>
  );
}
