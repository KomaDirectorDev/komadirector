/**
 * When Save and Save as are available. This is the one place that decides it, from the open
 * project the UI shows: the top bar, the shell's menu (`menu.setDisabled`) and the shortcuts all follow it.
 */

/** Why Save or Save as cannot run now: the button's tooltip, and the notice after a shortcut. */
export const SAVE_BLOCKED = {
  loading: "The open project is still loading.",
  noProject: "No project is open.",
  saving: "The project is still being saved.",
  switching: "Another project command is still in progress.",
  // The core copies only an untitled project; Save as for a saved one is not supported.
  alreadySaved: "Save as works only for an Untitled project. This project already has a folder of its own.",
} as const;

/** The contract's menu command ids of Save and Save as. */
export type SaveMenuItem = "project.save" | "project.saveAs";

/** For each command, the reason it is unavailable, or `null` when it can run. */
export interface SaveCommands {
  save: string | null;
  saveAs: string | null;
}

/** What the decision needs; `project` is `null` with no project open and `undefined` until it was read. */
export interface SaveSituation {
  project: { untitled: boolean } | null | undefined;
  /** Save as is copying the project. */
  saving: boolean;
  /** New, Open, Close, Save or Save as is under way, its dialog or question included. */
  switching: boolean;
}

/** Whether Save and Save as can run in this situation, and if not, why. */
export function saveCommands({ project, saving, switching }: SaveSituation): SaveCommands {
  const both = (reason: string): SaveCommands => ({ save: reason, saveAs: reason });
  if (saving) return both(SAVE_BLOCKED.saving);
  if (switching) return both(SAVE_BLOCKED.switching);
  if (project === undefined) return both(SAVE_BLOCKED.loading);
  if (project === null) return both(SAVE_BLOCKED.noProject);
  return { save: null, saveAs: project.untitled ? null : SAVE_BLOCKED.alreadySaved };
}

/** The menu items the shell must show disabled for `state`. */
export function disabledMenuCommands(state: SaveCommands): SaveMenuItem[] {
  const items: SaveMenuItem[] = [];
  if (state.save !== null) items.push("project.save");
  if (state.saveAs !== null) items.push("project.saveAs");
  return items;
}

type SaveKey = Pick<KeyboardEvent, "key" | "code" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">;

/**
 * The save command a key event asks for: Mod+S or Mod+Shift+S (Cmd on macOS, Ctrl elsewhere). Alt is
 * excluded, so AltGr+S still types its character. A layout without Latin letters and an IME
 * that is composing ("Process") are matched by the key's position instead of its letter.
 */
export function isSaveShortcut(e: SaveKey): "save" | "saveAs" | null {
  if (!(e.ctrlKey || e.metaKey) || e.altKey) return null;
  const byPosition = e.key === "Process" || (e.key.length === 1 && e.key.charCodeAt(0) > 127);
  if (e.key.toLowerCase() !== "s" && !(byPosition && e.code === "KeyS")) return null;
  return e.shiftKey ? "saveAs" : "save";
}
