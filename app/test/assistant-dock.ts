/**
 * Opens the assistant dock reliably regardless of its persisted `ui.assistant.open` setting
 * and regardless of when `GET /settings` arrives, and waits until the core has saved what
 * the dock needs to be there again after a restart.
 */
import { type CoreClient, call } from "@komadirector/core-client";
import type { Page } from "playwright-core";

/** Default time limit for the assistant dock to become visible. */
export const ASSISTANT_DOCK_TIMEOUT_MS = 15_000;

/**
 * Ensures the assistant dock is open and visible, without racing against `GET /settings`.
 *
 * `useDock` defaults `open` to `false` until `GET /settings` resolves, and renders the dock and
 * `assistant-indicator`'s `aria-pressed` from the same `dock.open` value. Checking `isVisible()`
 * in Node and clicking in a separate round-trip can lose the race when saved `ui.assistant.open`
 * arrives in between and turns the click into a close. Checking `aria-pressed` and clicking in one
 * synchronous browser turn avoids that gap: if the saved `true` already rendered, nothing is clicked;
 * otherwise the click opens the dock and writes `true`. Note: if an older `GET /settings` answer
 * with `ui.assistant.open` closed or unset arrives after the click's write, the app can still close
 * the dock again.
 */
export async function openAssistantDock(page: Page, timeoutMs = ASSISTANT_DOCK_TIMEOUT_MS): Promise<void> {
  const indicator = page.getByTestId("assistant-indicator");
  await indicator.waitFor({ state: "visible", timeout: timeoutMs });
  await indicator.evaluate((button: HTMLElement) => {
    if (button.getAttribute("aria-pressed") !== "true") button.click();
  });
  await page.getByTestId("assistant-dock").waitFor({ state: "visible", timeout: timeoutMs });
}

/** Default time limit for the core to save the dock's settings. */
export const DOCK_SAVED_TIMEOUT_MS = 10_000;

/**
 * Waits until the core has saved that the assistant dock is open and which agent is chosen.
 *
 * Both show in the page before the core has answered the write. A core killed in between never saved them, and
 * the next one shows the dock closed: its message box is not in the page then, however long a test waits. Call
 * this between opening the dock and killing the core.
 */
export async function assistantDockSaved(client: CoreClient, agent: string, timeoutMs = DOCK_SAVED_TIMEOUT_MS): Promise<void> {
  const wanted = { "ui.assistant.open": true, "assistant.agent": agent };
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const { values } = await call(client.api.GET("/settings"));
    const missing = Object.entries(wanted).filter(([key, value]) => values[key] !== value).map(([key]) => key);
    if (missing.length === 0) return;
    if (Date.now() > deadline) throw new Error(`the core did not save within ${timeoutMs} ms: ${missing.join(", ")}`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}
