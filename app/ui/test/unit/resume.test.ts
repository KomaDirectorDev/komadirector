import assert from "node:assert/strict";
import { test } from "node:test";
import { useUi } from "../../src/state/ui.ts";
import { isUserAction } from "../../src/frame/userAction.ts";
import { MAX_PROJECT_VIEWS, gapBesideChoice, isProjectViews, isReopenLast, rememberView, restoredGap, sameView, viewFor } from "../../src/frame/resume-model.ts";

test("reopenLast takes only booleans", () => {
  assert.equal(isReopenLast(true), true);
  assert.equal(isReopenLast(false), true);
  assert.equal(isReopenLast("false"), false);
  assert.equal(isReopenLast(null), false);
});

test("project views are a plain object", () => {
  assert.equal(isProjectViews({}), true);
  assert.equal(isProjectViews([]), false);
  assert.equal(isProjectViews(null), false);
  assert.equal(isProjectViews("x"), false);
});

test("viewFor reads a remembered view and ignores malformed ones", () => {
  const views = {
    "/a": { workspace: "fill", gap: ["c001", "c002"] },
    "/b": { workspace: "timeline", gap: null },
    "/c": { workspace: "nowhere", gap: null },
    "/d": { workspace: "arrange", gap: ["c001"] },
    "/e": { workspace: "fill", gap: ["c001", ""] },
    "/f": "fill",
    "/g": null,
  };
  assert.deepEqual(viewFor(views, "/a"), { workspace: "fill", gap: ["c001", "c002"] });
  assert.deepEqual(viewFor(views, "/b"), { workspace: "timeline", gap: null });
  assert.equal(viewFor(views, "/c"), null);
  assert.deepEqual(viewFor(views, "/d"), { workspace: "arrange", gap: null }, "a bad gap falls back to the first gap");
  assert.deepEqual(viewFor(views, "/e"), { workspace: "fill", gap: null });
  assert.equal(viewFor(views, "/f"), null);
  assert.equal(viewFor(views, "/g"), null);
  assert.equal(viewFor(views, "/missing"), null);
});

test("sameView compares workspace and gap", () => {
  const view = { workspace: "fill" as const, gap: ["a", "b"] as [string, string] };
  assert.equal(sameView(null, view), false);
  assert.equal(sameView({ workspace: "fill", gap: ["a", "b"] }, view), true);
  assert.equal(sameView({ workspace: "timeline", gap: ["a", "b"] }, view), false);
  assert.equal(sameView({ workspace: "fill", gap: ["a", "c"] }, view), false);
  assert.equal(sameView({ workspace: "fill", gap: null }, view), false);
  assert.equal(sameView({ workspace: "fill", gap: null }, { workspace: "fill", gap: null }), true);
});

test("rememberView puts the project first and keeps a bounded list", () => {
  let views: Record<string, unknown> = {};
  for (let i = 0; i < MAX_PROJECT_VIEWS + 5; i++) views = rememberView(views, `/p${i}`, { workspace: "fill", gap: null });
  const keys = Object.keys(views);
  assert.equal(keys.length, MAX_PROJECT_VIEWS);
  assert.equal(keys[0], `/p${MAX_PROJECT_VIEWS + 4}`, "most recent first");
  assert.equal(keys.includes("/p0"), false, "the least recently used is forgotten");
  views = rememberView(views, "/p10", { workspace: "timeline", gap: ["x", "y"] });
  assert.deepEqual(Object.keys(views).slice(0, 2), ["/p10", `/p${MAX_PROJECT_VIEWS + 4}`]);
  assert.equal(Object.keys(views).length, MAX_PROJECT_VIEWS);
  assert.deepEqual(viewFor(views, "/p10"), { workspace: "timeline", gap: ["x", "y"] });
});

test("restoring the gap that is chosen already keeps its array, so it is no new choice", () => {
  const chosen: [string, string] = ["a", "b"];
  const other: [string, string] = ["b", "c"];
  assert.equal(restoredGap(["a", "b"], chosen), chosen);
  assert.equal(restoredGap(null, chosen), chosen);
  assert.equal(restoredGap(other, chosen), other);
  assert.equal(restoredGap(other, null), other);
  assert.equal(restoredGap(null, null), null);
});

test("beside an early choice the remembered gap waits for Fill, and never replaces a gap on screen or chosen", () => {
  const chosen: [string, string] = ["a", "b"];
  const saved: [string, string] = ["b", "c"];
  assert.equal(gapBesideChoice(saved, "timeline", null), saved);
  assert.equal(gapBesideChoice(saved, "arrange", chosen), chosen);
  assert.equal(gapBesideChoice(saved, "fill", null), null, "Fill shows its first gap already");
  assert.equal(gapBesideChoice(saved, "fill", chosen), chosen);
  assert.equal(gapBesideChoice(null, "timeline", null), null);
});

test("a workspace chosen by the user settles the view until the next opening; one chosen by the app does not", () => {
  const ui = () => useUi.getState();
  ui().setWorkspace("arrange", "app");
  assert.equal(ui().viewSettled, false);
  ui().setWorkspace("arrange");
  assert.equal(ui().viewSettled, true, "also the workspace already shown");
  ui().resetProjectState();
  assert.equal(ui().viewSettled, false);
  assert.equal(ui().viewChosen, false);
  ui().settleView("app");
  assert.deepEqual([ui().viewSettled, ui().viewChosen], [true, false], "settled without a choice");
  ui().settleView();
  assert.equal(ui().viewChosen, true, "the user acts after that");
  ui().settleView("app");
  assert.equal(ui().viewChosen, true);
  ui().resetProjectState();
});

test("only what has an effect is an action of the user", () => {
  const on = (control: boolean) => ({ closest: () => (control ? {} : null) });
  const event = (type: string, change: object = {}) => ({ type, isTrusted: true, defaultPrevented: false, target: on(true), ...change });
  assert.equal(isUserAction(event("input")), true);
  assert.equal(isUserAction(event("pointerdown", { pointerType: "mouse" })), true);
  assert.equal(isUserAction(event("click")), true);
  assert.equal(isUserAction(event("click", { target: on(false) })), false, "beside every control");
  assert.equal(isUserAction(event("pointerdown", { target: null })), false);
  assert.equal(isUserAction(event("keydown")), false, "a modifier, or a key nothing takes");
  assert.equal(isUserAction(event("keydown", { defaultPrevented: true })), true, "a shortcut the app took");
  assert.equal(isUserAction(event("focus")), false);
  for (const type of ["input", "pointerdown", "click"]) assert.equal(isUserAction(event(type, { isTrusted: false })), false, "made by a script");
});

test("a touch counts at once only where a finger drags; elsewhere the click after it does", (t) => {
  const touch = (touchAction: string, pointerType = "touch", handle = false) => {
    const parent = { touchAction, parentElement: null };
    const target = { touchAction: "auto", parentElement: parent, closest: (selector: string) => (handle || !selector.includes("slider") ? {} : null) };
    return { type: "pointerdown", isTrusted: true, defaultPrevented: false, pointerType, target };
  };
  const before = Object.getOwnPropertyDescriptor(globalThis, "getComputedStyle");
  Object.defineProperty(globalThis, "getComputedStyle", { configurable: true, value: (element: { touchAction: string }) => element });
  t.after(() => {
    if (before) Object.defineProperty(globalThis, "getComputedStyle", before);
    else Reflect.deleteProperty(globalThis, "getComputedStyle");
  });
  assert.equal(isUserAction(touch("auto")), false, "it can be the start of a swipe");
  assert.equal(isUserAction(touch("auto", "pen")), false);
  assert.equal(isUserAction(touch("none")), true, "a drag, such as moving a cut");
  assert.equal(isUserAction(touch("auto", "touch", true)), true, "the handle of a key, or the mask");
  assert.equal(isUserAction({ ...touch("auto"), type: "click" }), true);
});
