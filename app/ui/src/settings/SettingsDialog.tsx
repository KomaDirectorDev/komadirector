/**
 * The app settings dialog: General (theme, thumbnails, updates), Connections, Agents and
 * Default plugins. App-wide (user) settings only; nothing here goes into a project. Each section saves
 * on its own, and the next job uses the new values (running jobs keep the old ones).
 */
import { type KeyboardEvent, type ReactNode, useRef } from "react";
import { AgentsSection } from "./AgentsSection.tsx";
import { ConnectionsSection, type CoreRestart } from "./ConnectionsSection.tsx";
import { DefaultPluginsSection } from "./DefaultPluginsSection.tsx";

export type SettingsSection = "general" | "connections" | "agents" | "plugins";

const SECTIONS: { id: SettingsSection; label: string }[] = [
  { id: "general", label: "General" },
  { id: "connections", label: "Connections" },
  { id: "agents", label: "Agents" },
  { id: "plugins", label: "Default plugins" },
];

/** What the settings dialog shows: the list of sections and the chosen one. Its owner opens and closes it, and restarts the core for it. */
export function SettingsDialogBody({ open, section, onSection, general, coreRestart, onClose, closeDisabled }: {
  /** Sections other than General mount only while the dialog is open, so no draft outlives it. */
  open: boolean;
  section: SettingsSection;
  onSection: (section: SettingsSection) => void;
  general: ReactNode;
  coreRestart: CoreRestart;
  onClose: () => void;
  closeDisabled: boolean;
}) {
  const tabs = useRef<Map<SettingsSection, HTMLButtonElement>>(new Map());
  const onTabKey = (event: KeyboardEvent<HTMLDivElement>) => {
    const index = SECTIONS.findIndex((s) => s.id === section);
    let next = -1;
    if (event.key === "ArrowDown" || event.key === "ArrowRight") next = (index + 1) % SECTIONS.length;
    else if (event.key === "ArrowUp" || event.key === "ArrowLeft") next = (index - 1 + SECTIONS.length) % SECTIONS.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = SECTIONS.length - 1;
    if (next < 0) return;
    event.preventDefault();
    const id = SECTIONS[next]!.id;
    onSection(id);
    tabs.current.get(id)?.focus();
  };
  return (
    <div className="settings-dialog">
      <header className="settings-head">
        <h2 id="settings-title">Settings</h2>
        <span className="spacer" />
        <button type="button" aria-label="Close settings" disabled={closeDisabled} onClick={onClose}>✕</button>
      </header>
      <div className="settings-body">
        <div className="settings-nav" role="tablist" aria-orientation="vertical" aria-label="Settings sections" onKeyDown={onTabKey}>
          {SECTIONS.map((s) => (
            <button
              key={s.id}
              ref={(el) => { if (el) tabs.current.set(s.id, el); else tabs.current.delete(s.id); }}
              type="button"
              role="tab"
              id={`settings-tab-${s.id}`}
              aria-selected={section === s.id}
              aria-controls={`settings-panel-${s.id}`}
              tabIndex={section === s.id ? 0 : -1}
              data-testid={`settings-nav-${s.id}`}
              onClick={() => onSection(s.id)}
            >
              {s.label}
            </button>
          ))}
        </div>
        {SECTIONS.map((s) => (
          <div
            key={s.id}
            className="settings-pane"
            role="tabpanel"
            id={`settings-panel-${s.id}`}
            aria-labelledby={`settings-tab-${s.id}`}
            hidden={section !== s.id}
            data-testid={`settings-section-${s.id}`}
          >
            {s.id === "general" ? general : null}
            {open && s.id === "connections" ? <ConnectionsSection coreRestart={coreRestart} /> : null}
            {open && s.id === "agents" ? <AgentsSection /> : null}
            {open && s.id === "plugins" ? <DefaultPluginsSection /> : null}
          </div>
        ))}
      </div>
      <footer className="settings-foot">
        <button type="button" disabled={closeDisabled} onClick={onClose}>Done</button>
      </footer>
    </div>
  );
}
