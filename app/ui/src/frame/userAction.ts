/** The one rule for what counts as the user acting in the workspace on screen; `Workbench` asks it for every event there. */

/** What can be used with the pointer: a press beside these only focuses the window or scrolls. */
const CONTROLS = "button, a[href], input, select, textarea, label, summary, canvas, video, [tabindex], [draggable=true]";

/** What the rule looks at in an event. */
export interface ActionEvent {
  type: string;
  /** False for an event a script made. */
  isTrusted: boolean;
  /** For a key: something in the app took it. */
  defaultPrevented: boolean;
  target: unknown;
}

/**
 * Whether `event` is the user doing something, judged by its effect and not by the key or button: text or a value
 * was entered, a control was pressed or clicked, or the app took a key as its shortcut. So a modifier key, scrolling
 * and a press that only focuses the window are none. A key that types or clicks is followed by that event.
 */
export function isUserAction({ type, isTrusted, defaultPrevented, target }: ActionEvent): boolean {
  if (!isTrusted) return false;
  if (type === "input") return true;
  if (type === "keydown") return defaultPrevented;
  if (type !== "pointerdown" && type !== "click") return false;
  return (target as Partial<Element> | null)?.closest?.(CONTROLS) != null;
}
