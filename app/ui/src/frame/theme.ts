export type Theme = "system" | "light" | "dark";

export const THEME_SETTING_KEY = "ui.theme";

export const THEMES: readonly { id: Theme; label: string }[] = [
  { id: "system", label: "Default" },
  { id: "light", label: "Light" },
  { id: "dark", label: "Dark" },
];

export function isTheme(value: unknown): value is Theme {
  return value === "system" || value === "light" || value === "dark";
}

/** Sets `data-theme="light|dark"` on the root element, or removes it for `system`. */
export function applyDocumentTheme(theme: Theme, root: HTMLElement = document.documentElement): void {
  if (theme === "system") root.removeAttribute("data-theme");
  else root.setAttribute("data-theme", theme);
}
