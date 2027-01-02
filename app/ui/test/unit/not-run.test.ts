import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { type CommandWork, whyNotRun } from "../../src/frame/notRun.ts";

const idle = { running: null, last: null, saving: false };
const work = (command: CommandWork["command"], opening = "a", folder?: string): CommandWork => ({ command, opening, folder });

describe("whyNotRun", () => {
  test("another command under way: names both, and the copy when Save as is running", () => {
    const running = work("project.open");
    assert.deepEqual(whyNotRun(work("project.close"), { ...idle, running }), {
      reason: "busy",
      text: "Close did not run: Open was still in progress. Choose it again if you still want it.",
    });
    assert.match(whyNotRun(work("project.new"), { ...idle, running: work("project.saveAs"), saving: true }).text!, /^New did not run: the project was still being saved\./);
  });

  test("what is under way already is not named, whatever project the click was for", () => {
    const repeated = { reason: "repeated", text: null };
    assert.deepEqual(whyNotRun(work("project.close"), { ...idle, running: work("project.close") }), repeated);
    assert.deepEqual(whyNotRun(work("project.close", "none"), { ...idle, running: work("project.close") }), repeated);
    // Save of an untitled project is Save as.
    assert.deepEqual(whyNotRun(work("project.save"), { ...idle, running: work("project.saveAs") }), repeated);
  });

  test("Undo and Redo of the menu are named too", () => {
    assert.match(whyNotRun(work("edit.undo"), idle).text!, /^Undo did not run: the open project had just changed\./);
    assert.equal(whyNotRun(work("edit.redo"), idle).reason, "project-changed");
  });

  test("Open of another folder is another wish", () => {
    const running = work("project.open", "a", "/one");
    assert.equal(whyNotRun(work("project.open", "a", "/one"), { ...idle, running }).reason, "repeated");
    assert.equal(whyNotRun(work("project.open", "a", "/two"), { ...idle, running }).reason, "busy");
    assert.equal(whyNotRun(work("project.open"), { ...idle, running }).reason, "busy");
  });

  test("nothing under way: the project changed, unless it is the click that was just done", () => {
    const last = work("project.close", "a");
    assert.deepEqual(whyNotRun(work("project.close", "a"), { ...idle, last }), { reason: "repeated", text: null });
    const other = whyNotRun(work("project.close", "b"), { ...idle, last });
    assert.equal(other.reason, "project-changed");
    assert.match(other.text!, /^Close did not run: the open project had just changed\./);
    assert.equal(whyNotRun(work("project.new", "a"), { ...idle, last }).reason, "project-changed");
  });
});
