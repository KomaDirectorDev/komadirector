import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { SAVE_BLOCKED, disabledMenuCommands, isSaveShortcut, saveCommands } from "../../src/frame/saveCommands.ts";

const idle = { saving: false, switching: false };

describe("saveCommands", () => {
  test("an untitled project: Save and Save as are both available", () => {
    const state = saveCommands({ project: { untitled: true }, ...idle });
    assert.deepEqual(state, { save: null, saveAs: null });
    assert.deepEqual(disabledMenuCommands(state), []);
  });

  test("a saved project: Save is available, Save as says why it is not", () => {
    const state = saveCommands({ project: { untitled: false }, ...idle });
    assert.deepEqual(state, { save: null, saveAs: SAVE_BLOCKED.alreadySaved });
    assert.deepEqual(disabledMenuCommands(state), ["project.saveAs"]);
  });

  test("no project, or one not read yet: both are off, each with its reason", () => {
    for (const [project, reason] of [[null, SAVE_BLOCKED.noProject], [undefined, SAVE_BLOCKED.loading]] as const) {
      const state = saveCommands({ project, ...idle });
      assert.deepEqual(state, { save: reason, saveAs: reason });
      assert.deepEqual(disabledMenuCommands(state), ["project.save", "project.saveAs"]);
    }
  });

  test("while Save as copies or a project command runs, both are off", () => {
    for (const untitled of [true, false]) {
      const project = { untitled };
      assert.equal(saveCommands({ project, saving: true, switching: false }).save, SAVE_BLOCKED.saving);
      assert.equal(saveCommands({ project, saving: true, switching: true }).saveAs, SAVE_BLOCKED.saving);
      assert.deepEqual(saveCommands({ project, saving: false, switching: true }), { save: SAVE_BLOCKED.switching, saveAs: SAVE_BLOCKED.switching });
    }
  });
});

describe("isSaveShortcut", () => {
  const key = (over: object) => ({ key: "s", code: "KeyS", ctrlKey: true, metaKey: false, altKey: false, shiftKey: false, ...over });

  test("Mod+S is Save, Mod+Shift+S is Save as", () => {
    assert.equal(isSaveShortcut(key({})), "save");
    assert.equal(isSaveShortcut(key({ ctrlKey: false, metaKey: true })), "save");
    assert.equal(isSaveShortcut(key({ key: "S", shiftKey: true })), "saveAs");
  });

  test("plain S, AltGr+S and other keys are not", () => {
    assert.equal(isSaveShortcut(key({ ctrlKey: false })), null);
    assert.equal(isSaveShortcut(key({ altKey: true })), null);
    assert.equal(isSaveShortcut(key({ key: "a", code: "KeyA" })), null);
  });

  test("the S key of a Korean layout or during IME composition counts; another Latin layout's key there does not", () => {
    // A Korean keyboard produces Hangul on the physical KeyS.
    assert.equal(isSaveShortcut(key({ key: "\u3134" })), "save");
    assert.equal(isSaveShortcut(key({ key: "Process" })), "save");
    assert.equal(isSaveShortcut(key({ key: "o" })), null, "Dvorak's O sits on KeyS");
    assert.equal(isSaveShortcut(key({ key: "s", code: "Semicolon" })), "save", "Dvorak's S");
  });
});
