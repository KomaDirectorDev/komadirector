// The application menu. Each item only reports its command to the UI (`menu.command`); the UI decides what it does.
import { MENU_DISABLED_AT_START, MenuCommand } from "@komadirector/shell-contract";
import { Menu, type MenuItemConstructorOptions } from "electron";

/**
 * Shows the items of `disabled` disabled and every other command's item enabled. The UI names them
 * (`menu.setDisabled`): the menu never works out a project's state itself.
 */
export function setMenuDisabled(menu: Menu | null, disabled: readonly MenuCommand[]): void {
  for (const id of MenuCommand.options) {
    const item = menu?.getMenuItemById(id);
    if (item) item.enabled = !disabled.includes(id);
  }
}

/** Builds the menu as it is before the UI's first report (`MENU_DISABLED_AT_START`). */
export function buildMenu(send: (command: MenuCommand) => void): Menu {
  const item = (id: MenuCommand, label: string, accelerator?: string): MenuItemConstructorOptions => ({
    id,
    label,
    enabled: !MENU_DISABLED_AT_START.includes(id),
    ...(accelerator !== undefined && { accelerator }),
    click: () => send(id),
  });
  const isMac = process.platform === "darwin";
  const template: MenuItemConstructorOptions[] = [
    ...(isMac ? [{ role: "appMenu" as const }] : []),
    {
      label: "File",
      submenu: [
        item("project.new", "New Project…", "CmdOrCtrl+N"),
        item("project.open", "Open Project…", "CmdOrCtrl+O"),
        item("project.save", "Save", "CmdOrCtrl+S"),
        item("project.saveAs", "Save Project As…", "CmdOrCtrl+Shift+S"),
        item("project.close", "Close Project", "CmdOrCtrl+Shift+W"),
        { type: "separator" },
        item("app.settings", "Settings…", "CmdOrCtrl+,"),
        ...(isMac ? [] : [{ type: "separator" as const }, { role: "quit" as const }]),
      ],
    },
    {
      label: "Edit",
      submenu: [
        // The UI decides what these two do: text in a field, or the cuts of the Grid. The keys go to the page, which
        // leaves them to a text field that has the focus.
        { ...item("edit.undo", "Undo", "CmdOrCtrl+Z"), registerAccelerator: false },
        { ...item("edit.redo", "Redo", isMac ? "Shift+Cmd+Z" : "Ctrl+Y"), registerAccelerator: false },
        { type: "separator" },
        { role: "cut" },
        { role: "copy" },
        { role: "paste" },
        ...(isMac ? [{ role: "pasteAndMatchStyle" as const }] : []),
        { role: "delete" },
        ...(isMac ? [] : [{ type: "separator" as const }]),
        { role: "selectAll" },
      ],
    },
    {
      label: "View",
      submenu: [
        item("workspace.arrange", "Arrange", "CmdOrCtrl+1"),
        item("workspace.fill", "Fill", "CmdOrCtrl+2"),
        item("workspace.timeline", "Timeline", "CmdOrCtrl+3"),
        { type: "separator" },
        { role: "reload" },
        { role: "toggleDevTools" },
        { role: "togglefullscreen" },
      ],
    },
    { role: "windowMenu" },
    {
      role: "help",
      submenu: [item("help.openLogs", "Open Log Folder"), { type: "separator" }, item("help.about", "About KomaDirector")],
    },
  ];
  return Menu.buildFromTemplate(template);
}
