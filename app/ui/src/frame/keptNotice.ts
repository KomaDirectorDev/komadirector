/** What the UI says about the untitled projects kept in app data, apart from React for its tests. */

/** What the words need of the core's `KeptUntitledView`. */
interface Kept {
  folder: string;
  /** Seconds since the epoch. */
  modified: number;
  cuts: number;
}

/** Names a kept project by what the user can tell it by: they are all called "Untitled". */
export function keptLabel(project: Pick<Kept, "modified" | "cuts">, locale?: string): string {
  const changed = new Date(project.modified * 1000).toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });
  return `Untitled · ${project.cuts} ${project.cuts === 1 ? "cut" : "cuts"} · changed ${changed}`;
}

/**
 * The folders the notice beside an open project counts, and the one it reopens with one click: the project
 * just left (`left`), else the only one there is. `left` counts before the core's list has it.
 */
export function keptNotice(
  kept: ReadonlyArray<Pick<Kept, "folder">>,
  left: string | null,
  shown: string,
): { folders: string[]; reopenFolder: string | null } {
  const folders = [...new Set([...kept.map((k) => k.folder), ...(left ? [left] : [])])].filter((f) => f !== shown);
  const reopenFolder = left && folders.includes(left) ? left : folders.length === 1 ? folders[0]! : null;
  return { folders, reopenFolder };
}
