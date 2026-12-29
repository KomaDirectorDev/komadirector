/**
 * Closing the window or quitting while the core screen is shown: no core runs, or none answers. The
 * workbench is gone, and with it every draft but the assistant messages kept in memory, so only those can hold the
 * window.
 */
import { draftsToSave } from "../state/projectDrafts.ts";

/**
 * Whether the page has the window wait for its answer, whatever the core's state: a ready core can fail its health
 * check. With nothing kept, as at the start of the app, nothing waits.
 */
export function gateHoldsClose(): boolean {
  return draftsToSave().length > 0;
}
