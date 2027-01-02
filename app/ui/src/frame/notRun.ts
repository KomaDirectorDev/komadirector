/**
 * A project command the user chose that is not run: another one is under way, or the menu was clicked for
 * another project than the one shown. It is never run later: by then another project may be on screen, and a
 * Close would close that one. The user is told instead, unless what they asked for is being done already.
 */
/** The project commands by their menu id (`MenuCommand`). Recent and Reopen Untitled are Open. */
export type ProjectCommand = "project.new" | "project.open" | "project.close" | "project.save" | "project.saveAs";
/** The menu commands that belong to a project: they are not run for another one than they were chosen for. */
export type OpeningCommand = ProjectCommand | "edit.undo" | "edit.redo";
/** The contract's `UiNotRunReason`. */
export type NotRunReason = "busy" | "repeated" | "project-changed";

/** What a command does, to tell a second click from another wish. */
export interface CommandWork {
  command: OpeningCommand;
  /** The opening it was chosen in. */
  opening: string;
  /** Open: the folder, once it is known; never logged. */
  folder?: string | undefined;
}

const LABELS: Record<OpeningCommand, string> = {
  "edit.undo": "Undo",
  "edit.redo": "Redo",
  "project.new": "New",
  "project.open": "Open",
  "project.close": "Close",
  "project.save": "Save",
  "project.saveAs": "Save as",
};

/** For an untitled project Save asks for a folder like Save as: the same work. */
const kind = (command: OpeningCommand) => (command === "project.saveAs" ? "project.save" : command);

/** What is going on when a command is refused. */
export interface NotRunSituation {
  /** The command under way, if any. */
  running: CommandWork | null;
  /** The last command that replaced the open project: a double click's second half can arrive after it. */
  last: CommandWork | null;
  /** Save as is copying, on its own or as part of a Close or New. */
  saving: boolean;
}

/** Why `asked` is not run, for the log, and what the user is told: `null` when it is being (or was) done already. */
export function whyNotRun(asked: CommandWork, { running, last, saving }: NotRunSituation): { reason: NotRunReason; text: string | null } {
  const same = (other: CommandWork) => kind(other.command) === kind(asked.command) && other.folder === asked.folder;
  if (running ? same(running) : last !== null && same(last) && last.opening === asked.opening) {
    return { reason: "repeated", text: null };
  }
  const why = !running
    ? "the open project had just changed"
    : saving
      ? "the project was still being saved"
      : `${LABELS[running.command]} was still in progress`;
  return {
    reason: running ? "busy" : "project-changed",
    text: `${LABELS[asked.command]} did not run: ${why}. Choose it again if you still want it.`,
  };
}
