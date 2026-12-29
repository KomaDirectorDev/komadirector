// When the diagnostic logging warning shows: kept apart from the component so it is
// unit tested without a page.

/** What the settings panel knows about diagnostic logging. */
export interface DiagnosticLogView {
  /** The checkbox: the preference (with a pending write), or the environment's value when it decides. */
  checked: boolean;
  /** The mode in effect in the core, from `/settings` (undefined until it loads). */
  coreOn: boolean | undefined;
  /**
   * The mode the shell last reported through `log.mode` (whether it writes raw text), or undefined
   * while it is not known: before the first answer after mount (also after View › Reload) and after
   * every change made here.
   */
  shellOn: boolean | undefined;
}

/**
 * Whether the warning shows: while the checkbox is on, while the core reports the mode on, and while
 * the shell has not reported the mode off. The panel keeps no memory of an earlier click, so a
 * remounted panel (View › Reload) stays unconfirmed, with the warning up, until the shell answers.
 */
export function showDiagnosticWarning(view: DiagnosticLogView): boolean {
  return view.checked || view.coreOn === true || view.shellOn !== false;
}

/**
 * Whether the panel must ask the shell again: until the core's mode is known and the shell reports
 * the same mode. The shell reads the setting the core stored, so it can lag behind the core.
 */
export function shellNeedsRecheck(coreOn: boolean | undefined, shellOn: boolean | undefined): boolean {
  return coreOn === undefined || shellOn !== coreOn;
}
