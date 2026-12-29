import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  applySaveAsHello,
  applySaveAsProgress,
  beginLocalSaveAs,
  endLocalSaveAs,
  saveAsProgressText,
  shouldIgnoreSaveProgress,
  useSaveAsState,
} from "../../src/frame/saveAsState.ts";

function resetState(): void {
  useSaveAsState.setState({
    saving: false,
    localSaving: false,
    remoteSaving: false,
    progress: null,
    warning: null,
  });
}

describe("saveAsState", () => {
  test("saveAsProgressText formats indeterminate, file-count, and mid-file byte percentage progress", () => {
    assert.equal(saveAsProgressText(null), "Saving…");
    assert.equal(saveAsProgressText({ done: 0, total: 0, copiedBytes: 0, totalBytes: 0 }), "Saving…");
    assert.equal(saveAsProgressText({ done: 3, total: 10, copiedBytes: 0, totalBytes: 0 }), "Saving… 3 / 10");
    assert.equal(saveAsProgressText({ done: 3, total: 10, copiedBytes: 300, totalBytes: 1000 }), "Saving… 3 / 10 (30%)");
    assert.equal(saveAsProgressText({ done: 0, total: 1, copiedBytes: 512, totalBytes: 1024 }), "Saving… 0 / 1 (50%)");
    assert.equal(saveAsProgressText({ done: 2, total: 3, copiedBytes: 999, totalBytes: 1000 }), "Saving… 2 / 3 (99%)");
    assert.equal(saveAsProgressText({ done: 1, total: 1, copiedBytes: 2048, totalBytes: 1024 }), "Saving… 1 / 1 (100%)");
  });

  test("C3: inactive project.save_progress is never ignored even for a retired opening", () => {
    assert.equal(shouldIgnoreSaveProgress(true, true), true);
    assert.equal(shouldIgnoreSaveProgress(true, false), false);
    assert.equal(shouldIgnoreSaveProgress(false, true), false);
    assert.equal(shouldIgnoreSaveProgress(false, false), false);
  });

  test("useSaveAsState starts idle and updates cleanly", () => {
    resetState();
    assert.equal(useSaveAsState.getState().saving, false);
    assert.equal(useSaveAsState.getState().progress, null);

    applySaveAsProgress(true, { done: 2, total: 5, copiedBytes: 120, totalBytes: 300 });
    assert.equal(useSaveAsState.getState().saving, true);
    assert.equal(saveAsProgressText(useSaveAsState.getState().progress), "Saving… 2 / 5 (40%)");

    applySaveAsProgress(false, null);
    assert.equal(useSaveAsState.getState().saving, false);
    assert.equal(useSaveAsState.getState().progress, null);
  });

  test("(a): WebSocket hello restores active Save as on reconnect/reload and clears stale state when ended", () => {
    resetState();
    // Fresh page load / reload during Save as: hello carries saveProgress.
    applySaveAsHello({ done: 0, total: 1, copiedBytes: 256, totalBytes: 1024 });
    assert.equal(useSaveAsState.getState().saving, true);
    assert.equal(useSaveAsState.getState().remoteSaving, true);
    assert.equal(saveAsProgressText(useSaveAsState.getState().progress), "Saving… 0 / 1 (25%)");

    // Reconnect after Save as ended while disconnected: hello has no saveProgress -> not stuck busy.
    applySaveAsHello(null);
    assert.equal(useSaveAsState.getState().saving, false);
    assert.equal(useSaveAsState.getState().remoteSaving, false);
    assert.equal(useSaveAsState.getState().progress, null);

    // Local Save as in flight: hello without saveProgress (before core starts copying) preserves local busy state.
    beginLocalSaveAs();
    assert.equal(useSaveAsState.getState().saving, true);
    applySaveAsHello(null);
    assert.equal(useSaveAsState.getState().saving, true);
    assert.equal(useSaveAsState.getState().localSaving, true);

    // Reconnect mid-copy: hello updates live progress while staying busy.
    applySaveAsHello({ done: 0, total: 1, copiedBytes: 768, totalBytes: 1024 });
    assert.equal(useSaveAsState.getState().saving, true);
    assert.equal(saveAsProgressText(useSaveAsState.getState().progress), "Saving… 0 / 1 (75%)");

    // Local Save as finishes normally -> clears busy state and records any warning.
    endLocalSaveAs("some warning");
    assert.equal(useSaveAsState.getState().saving, false);
    assert.equal(useSaveAsState.getState().progress, null);
    assert.equal(useSaveAsState.getState().warning, "some warning");
  });

  test("(a): endLocalSaveAs with keepRemote preserves an active remote Save as", () => {
    resetState();
    applySaveAsHello({ done: 1, total: 2, copiedBytes: 500, totalBytes: 1000 });
    beginLocalSaveAs();
    applySaveAsProgress(true, { done: 1, total: 2, copiedBytes: 600, totalBytes: 1000 });
    endLocalSaveAs(null, true);
    assert.equal(useSaveAsState.getState().saving, true);
    assert.equal(useSaveAsState.getState().localSaving, false);
    assert.equal(useSaveAsState.getState().remoteSaving, true);
    assert.equal(saveAsProgressText(useSaveAsState.getState().progress), "Saving… 1 / 2 (60%)");
    applySaveAsProgress(false, null);
    assert.equal(useSaveAsState.getState().saving, false);
  });
});
