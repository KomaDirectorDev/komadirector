/** The one rule for what counts as the user acting in the workspace on screen; `Workbench` asks it for every event there. */

/** What can be used with the pointer: a press beside these only focuses the window or scrolls. */
const CONTROLS = "button, a[href], input, select, textarea, label, summary, canvas, video, [tabindex], [draggable=true]";

/** Controls that follow a finger without saying so in their styles: a key's handle and the mask. */
const DRAG_HANDLES = "[role=slider], canvas";

/** What the rule looks at in an event. */
export interface ActionEvent {
  type: string;
  /** False for an event a script made. */
  isTrusted: boolean;
  /** For a key: something in the app took it. */
  defaultPrevented: boolean;
  target: unknown;
  /** For a press: "mouse", "touch" or "pen". */
  pointerType?: string;
}

/** Whether a finger on `target` drags something there instead of scrolling: what it moved could be lost. */
function dragsByTouch(target: Element): boolean {
  if (target.closest(DRAG_HANDLES)) return true;
  for (let element: Element | null = target; element; element = element.parentElement) {
    if (getComputedStyle(element).touchAction === "none") return true;
  }
  return false;
}

/**
 * Whether `event` is the user doing something, judged by its effect and not by the key or button: text or a value
 * was entered, a control was pressed or clicked, or the app took a key as its shortcut. So a modifier key, scrolling
 * and a press that only focuses the window are none. A key that types or clicks is followed by that event. So is a
 * touch, which can also be the start of a swipe: it counts at once only where a finger drags.
 */
export function isUserAction({ type, isTrusted, defaultPrevented, target, pointerType }: ActionEvent): boolean {
  if (!isTrusted) return false;
  if (type === "input") return true;
  if (type === "keydown") return defaultPrevented;
  if (type !== "pointerdown" && type !== "click") return false;
  const element = target as Element | null;
  if (!element?.closest?.(CONTROLS)) return false;
  return type === "click" || pointerType === "mouse" || dragsByTouch(element);
}
