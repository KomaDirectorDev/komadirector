import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import type { CoreConnection } from "../core/useCore.ts";
import { OPENING_UNKNOWN } from "../core/projectScope.ts";
import { type ProjectView, useSetting, useSettings, useShownOpening } from "../core/queries.ts";
import { SettingsDialogBody, type SettingsSection } from "../settings/SettingsDialog.tsx";
import { type AppInfo, MENU_DISABLED_AT_START, getShell } from "../shell/index.ts";
import { type Workspace, useUi } from "../state/ui.ts";
import { THUMB_SIZES, isThumbSize } from "../workspaces/arrange/grid.ts";
import { useEditCommands, watchTextFocus } from "../workspaces/arrange/useCutUndo.ts";
import type { Dock } from "../assistant/useDock.ts";
import { Indicators } from "./Indicators.tsx";
import { renderedProject, type useProjectCommands } from "./projectCommands.ts";
import type { OpeningCommand } from "./notRun.ts";
import { REOPEN_LAST_KEY, isReopenLast } from "./resume-model.ts";
import { type SaveMenuItem, disabledMenuCommands, isSaveShortcut } from "./saveCommands.ts";
import { saveAsProgressText, useSaveAsState } from "./saveAsState.ts";
import { THEME_SETTING_KEY, THEMES, applyDocumentTheme, isTheme } from "./theme.ts";
import { DiagnosticLogSetting } from "./DiagnosticLogSetting.tsx";
import { UpdateSettings, useUpdateStatus } from "./UpdateSettings.tsx";

const WORKSPACES: { id: Workspace; label: string }[] = [
  { id: "arrange", label: "Arrange" },
  { id: "fill", label: "Fill" },
  { id: "timeline", label: "Timeline" },
];

function folderName(folder: string): string {
  return folder.split(/[\\/]/).filter(Boolean).pop() ?? folder;
}

/** What the top bar and the window title call the project: "Untitled" until Save as. */
export function projectName(project: ProjectView): string {
  return project.untitled ? "Untitled" : folderName(project.folder);
}

/**
 * The top bar: project name, project commands and window title. A menu command names the opening it was
 * clicked for, and one for another opening than the one shown is not run; the user is told.
 *
 * Its height depends on the window width only: a text that changes is cut off and given in full in its tooltip, and a
 * control that comes and goes keeps its room (`.topbar` in styles.css). If the bar grew while a mouse button is down,
 * the workspace would move away from under the pointer and the click would be lost.
 */
export function TopBar({ project, core, commands, dock }: {
  /** The open project, `null` when none is open, undefined until the first read answered. */
  project: ProjectView | null | undefined;
  core: CoreConnection;
  commands: ReturnType<typeof useProjectCommands>;
  dock: Dock;
}) {
  const workspace = useUi((s) => s.workspace);
  const setWorkspace = useUi((s) => s.setWorkspace);
  const saving = useSaveAsState((s) => s.saving);
  const saveProgress = useSaveAsState((s) => s.progress);
  const settingsDialog = useRef<HTMLDialogElement>(null);
  const aboutDialog = useRef<HTMLDialogElement>(null);
  const errorDialog = useRef<HTMLDialogElement>(null);
  const [thumbSize, setThumbSize] = useSetting("ui.arrange.thumbSize", "medium", isThumbSize);
  // On by default (owner); the core reads it at the next launch.
  const [reopenLast, setReopenLast] = useSetting(REOPEN_LAST_KEY, true, isReopenLast);
  const [settingsOpen, setSettingsOpen] = useState(false);
  // Not in the dialog, which closes when the restart is stopped: the offer is still there when it opens again. A
  // restarted core mounts this bar anew.
  const [restartNeeded, setRestartNeeded] = useState(false);
  /** Restart core. The notice that says why it was stopped is behind the dialog, and so is what to do about it. */
  const restartCore = async (started: () => void) => {
    const outcome = await commands.restartCore(started);
    if (outcome === "restarted") setRestartNeeded(false);
    if (outcome === "stopped") settingsDialog.current?.close();
  };
  const [settingsSection, setSettingsSection] = useState<SettingsSection>("connections");
  const update = useUpdateStatus();
  const [restartRequested, setRestartRequested] = useState(false);
  const installingUpdate = restartRequested || update?.state === "installing";
  const [theme, setTheme, themeState] = useSetting(THEME_SETTING_KEY, "system", isTheme);
  const themeError = themeState.error?.message ?? null;
  const themeReady = useSettings().data !== undefined || themeState.pending;

  // From the gear, the menu's "Settings…" and Mod+, (the shell's menu accelerator and the key below may
  // both fire: opening an open dialog does nothing). It opens on Connections (owner), the update
  // button on General.
  const openSettings = (section: SettingsSection = "connections") => {
    const dialog = settingsDialog.current;
    if (dialog?.open) return;
    setSettingsSection(section);
    setSettingsOpen(true);
    dialog?.showModal();
  };
  const onShortcut = useEffectEvent((event: KeyboardEvent) => {
    const save = isSaveShortcut(event);
    if (save !== null) {
      // Works while typing too. Handled here, the key does not reach the menu's accelerator, and never the
      // browser's own "save page"; holding it down asks once.
      event.preventDefault();
      if (event.repeat || installingUpdate) return;
      void (save === "save" ? commands.save() : commands.saveAs());
      return;
    }
    if (event.key !== "," || !(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey || installingUpdate) return;
    event.preventDefault();
    openSettings();
  });
  // The assistant dock asks for Settings › Agents ("Add an agent", "Agent settings…").
  const settingsRequest = useUi((s) => s.settingsRequest);
  const onSettingsRequest = useEffectEvent((section: SettingsSection) => {
    if (!installingUpdate) openSettings(section);
  });
  useEffect(() => {
    if (settingsRequest) onSettingsRequest(settingsRequest.section);
  }, [settingsRequest]);
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onShortcut(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  const [info, setInfo] = useState<AppInfo | null>(null);
  const [shellError, setShellError] = useState<string | null>(null);
  useEffect(() => {
    void getShell().invoke("app.info").then(setInfo).catch((error: Error) => setShellError(error.message));
  }, []);

  // Apply the stored theme once settings have loaded so startup never flashes back to "system".
  useLayoutEffect(() => {
    if (!themeReady) return;
    applyDocumentTheme(theme);
  }, [themeReady, theme]);
  useEffect(() => {
    if (!themeReady) return;
    void getShell().invoke("window.setTheme", { theme }).catch((error: Error) => setShellError(error.message));
  }, [themeReady, theme]);

  // The shell's menu reports clicks with the opening the core had announced; the UI decides what they do. A
  // project command, or Undo and Redo, for another opening than the one shown was clicked while the screen was behind (or is
  // delivered late): it is never applied to what is shown now, and the user is told.
  const shownOpening = useShownOpening();
  const { onMenu: onEditMenu, disabled: disabledEdits } = useEditCommands(project, installingUpdate);
  const onMenu = useEffectEvent((command: string, opening: string | undefined) => {
    if (installingUpdate) return;
    // Before the first read answers no project is shown, so Undo and Redo can only mean the text of a field.
    const named = command.startsWith("project.") || (command.startsWith("edit.") && shownOpening !== OPENING_UNKNOWN);
    if (named && opening !== undefined && opening !== shownOpening) {
      commands.refuseForOtherProject(command as OpeningCommand, opening);
      return;
    }
    if (command === "project.new") void commands.newProject();
    else if (command === "project.open") void commands.openProject();
    else if (command === "project.save") void commands.save();
    else if (command === "project.saveAs") void commands.saveAs();
    else if (command === "project.close") void commands.closeProject();
    else if (command === "edit.undo" || command === "edit.redo") onEditMenu(command === "edit.undo" ? "undo" : "redo");
    else if (command === "app.settings") openSettings();
    else if (command === "help.about") aboutDialog.current?.showModal();
    else if (command === "help.openLogs") void getShell().invoke("log.openFolder").catch((error: Error) => setShellError(error.message));
    else if (command.startsWith("workspace.")) setWorkspace(command.slice("workspace.".length) as Workspace);
  });
  useEffect(() => getShell().listen("menu.command", ({ command, opening }) => onMenu(command, opening)), []);

  // The menu shows the same state as the buttons below and the keys: the shell only draws what it is told. When
  // this bar goes away (the core stopped or restarts) no project is known, so these items are off.
  const { saveState } = commands;
  const disabledItems = [...disabledMenuCommands(saveState), ...disabledEdits].join(" ");
  useEffect(() => {
    const items = disabledItems === "" ? [] : (disabledItems.split(" ") as (SaveMenuItem | (typeof disabledEdits)[number])[]);
    let told: string | null = null;
    return watchTextFocus((inText) => {
      const commands = inText ? items.filter((item) => !item.startsWith("edit.")) : items;
      if (commands.join(" ") === told) return;
      told = commands.join(" ");
      void getShell().invoke("menu.setDisabled", { commands }).catch((error: Error) => setShellError(error.message));
    });
  }, [disabledItems]);
  useEffect(() => () => {
    void getShell().invoke("menu.setDisabled", { commands: [...MENU_DISABLED_AT_START] }).catch(() => undefined);
  }, []);

  // The window title follows the project (the contract owns the title, not <title>).
  const suffix = " — KomaDirector";
  const folder = project ? projectName(project) : null;
  const title = folder ? folder.slice(0, 200 - suffix.length).replace(/[\uD800-\uDBFF]$/, "") + suffix : "KomaDirector";
  // With the title, the project on screen: the shell asks about closing only for the project shown (
  // review H3). While it is still being read none is named: `null` says that the user sees no project open, and
  // a quit right after a core restart would be refused for it.
  const rendered = renderedProject(project);
  const known = project !== undefined;
  const { opening: renderedOpening, folder: renderedFolder, revision: renderedRevision, unsaved: renderedUnsaved } = rendered ?? {};
  useEffect(() => {
    const shown = renderedOpening === undefined || renderedFolder === undefined || renderedRevision === undefined
      ? null
      : { opening: renderedOpening, folder: renderedFolder, revision: renderedRevision, unsaved: renderedUnsaved ?? false };
    void getShell().invoke("window.setTitle", { title, ...(known && { project: shown }) }).catch((error: Error) => setShellError(error.message));
  }, [title, known, renderedOpening, renderedFolder, renderedRevision, renderedUnsaved]);

  const updateOffer = update?.state === "available" ? "Update available" : update?.state === "downloaded" ? "Update ready" : null;
  // The open Settings dialog shows a theme error itself.
  const shownThemeError = themeError && !settingsOpen ? `Could not save theme: ${themeError}` : null;
  const errors = [shellError, shownThemeError].filter((message) => message !== null);
  const coreState = core.status?.state ?? "…";
  const coreHealth = core.health && !("error" in core.health) ? `api ${core.health.apiVersion}` : "…";
  const coreEvents = core.events ?? "…";
  const appInfo = info ? ` · ${info.version} · ${info.platform} · ${info.shell} shell` : "";

  return (
    <header className="topbar">
      <span className="brand">KomaDirector</span>
      <span className="project-name" data-testid="project-name" title={project?.folder}>
        <span>{project ? projectName(project) : "No project"}</span>
      </span>
      <button
        type="button"
        data-testid="save"
        disabled={saveState.save !== null}
        aria-keyshortcuts="Control+S Meta+S"
        title={saveState.save ?? "Save (Ctrl+S)"}
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => void commands.save()}
      >
        Save
      </button>
      <button
        type="button"
        className={project?.untitled ? "save-as primary" : "save-as"}
        data-testid="save-as"
        disabled={saveState.saveAs !== null}
        aria-busy={saving || undefined}
        aria-keyshortcuts="Control+Shift+S Meta+Shift+S"
        title={saving ? saveAsProgressText(saveProgress) : saveState.saveAs ?? "Give the project a folder of its own (Ctrl+Shift+S)"}
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => void commands.saveAs()}
      >
        {/* The label also holds the button's width while the progress stands over it. */}
        <span className="label" aria-hidden={saving || undefined}>Save as…</span>
        {saving ? <span className="progress">{saveAsProgressText(saveProgress)}</span> : null}
      </button>
      <nav className="segmented workspace-switcher" aria-label="Workspace">
        {WORKSPACES.map((w) => (
          <button key={w.id} type="button" aria-pressed={workspace === w.id} data-testid={`workspace-${w.id}`} onClick={() => setWorkspace(w.id)}>
            {w.label}
          </button>
        ))}
      </nav>
      <span className="spacer" />
      <button type="button" disabled={saving} onClick={() => void commands.newProject()}>
        New…
      </button>
      <button type="button" disabled={saving} onClick={() => void commands.openProject()}>
        Open…
      </button>
      {/* Without a project it is not there, but keeps its room. */}
      <button type="button" className={project ? undefined : "room-only"} disabled={saving || !project} onClick={commands.closeProject}>
        Close
      </button>
      <Indicators dock={dock} />
      <button type="button" data-testid="settings-button" title="Settings (Ctrl+,)" onClick={() => openSettings()}>
        <span aria-hidden="true">⚙</span> Settings
      </button>
      {/* What comes and goes takes its room from the core status, so that the bar never needs another row for it. An
          error comes first: beside it the update button is only an arrow and the core status may be only its dot. */}
      <div className="topbar-end">
        {updateOffer ? (
          <button type="button" aria-label={updateOffer} title={updateOffer} onClick={() => openSettings("general")}>
            {errors.length > 0 ? "↑" : updateOffer}
          </button>
        ) : null}
        {errors.length > 0 ? (
          <span className="error" role="alert">
            <button type="button" aria-haspopup="dialog" data-testid="topbar-error" title={errors.join("\n")} onClick={() => errorDialog.current?.showModal()}>
              {shellError}
              {shellError && shownThemeError ? " · " : null}
              {shownThemeError ? <span data-testid="theme-error">{shownThemeError}</span> : null}
            </button>
          </span>
        ) : null}
        <span className="status" title={`core ${coreState} · ${coreHealth} · events ${coreEvents}${appInfo}`}>
          <span className={`dot ${core.status?.state === "ready" && core.events === "open" ? "ok" : "warn"}`} />
          <span className="status-text">
            core <span data-testid="core-state">{coreState}</span>
            {" · "}
            <span data-testid="core-health">{coreHealth}</span>
            {" · events "}
            <span data-testid="core-events">{coreEvents}</span>
            <span className="muted" data-testid="app-info">{appInfo}</span>
          </span>
        </span>
      </div>
      <dialog ref={settingsDialog} aria-labelledby="settings-title" data-testid="settings-dialog" onClose={() => setSettingsOpen(false)}
        onCancel={(event) => { if (installingUpdate) event.preventDefault(); }}>
        <SettingsDialogBody
          open={settingsOpen}
          section={settingsSection}
          onSection={setSettingsSection}
          coreRestart={{ needed: restartNeeded, need: () => setRestartNeeded(true), run: restartCore }}
          onClose={() => settingsDialog.current?.close()}
          closeDisabled={installingUpdate}
          general={(
            <div className="settings-fields">
              <div className="settings-row">
                <span id="theme-label">Theme</span>
                <div className="segmented" role="group" aria-labelledby="theme-label" data-testid="theme-setting">
                  {THEMES.map((t) => (
                    <button
                      key={t.id}
                      type="button"
                      aria-pressed={theme === t.id}
                      data-testid={`theme-${t.id}`}
                      onClick={() => setTheme(t.id)}
                    >
                      {t.label}
                    </button>
                  ))}
                </div>
              </div>
              {themeError && settingsOpen ? <p className="error" role="alert" data-testid="theme-error">Could not save theme: {themeError}</p> : null}
              <label className="settings-row">
                <span>Arrange thumbnail size</span>
                <select value={thumbSize} onChange={(e) => isThumbSize(e.target.value) && setThumbSize(e.target.value)}>
                  {Object.keys(THUMB_SIZES).map((size) => <option key={size}>{size}</option>)}
                </select>
              </label>
              <label className="settings-row">
                <span>Reopen the last project on launch</span>
                <input
                  type="checkbox"
                  data-testid="reopen-last-setting"
                  checked={reopenLast}
                  onChange={(e) => setReopenLast(e.target.checked)}
                />
              </label>
              <p className="settings-help" data-testid="reopen-last-note">
                An unsaved untitled project with work always reopens first on the next launch, ahead of the last saved project.
              </p>
              {update && update.state !== "unsupported" ? <UpdateSettings status={update} onRestartRequest={setRestartRequested} /> : null}
              <DiagnosticLogSetting />
            </div>
          )}
        />
      </dialog>
      <dialog ref={errorDialog} className="error-dialog" aria-labelledby="topbar-error-title" data-testid="topbar-error-dialog">
        <h2 id="topbar-error-title">Error</h2>
        {errors.map((message) => <p key={message}>{message}</p>)}
        <button type="button" onClick={() => errorDialog.current?.close()}>Close</button>
      </dialog>
      <dialog ref={aboutDialog} aria-labelledby="about-title">
        <h2 id="about-title">About KomaDirector</h2>
        <p>You direct. AI draws the in-betweens.</p>
        <p>Copyright © 2026 wruwami. All rights reserved.</p>
        {info ? <p>Version {info.version} · {info.platform}</p> : null}
        <button type="button" onClick={() => aboutDialog.current?.close()}>Close</button>
      </dialog>
    </header>
  );
}
