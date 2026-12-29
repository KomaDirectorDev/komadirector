import assert from "node:assert/strict";
import { test } from "node:test";
import { THEMES, applyDocumentTheme, isTheme } from "../../src/frame/theme.ts";

test("isTheme accepts only system, light and dark", () => {
  assert.equal(isTheme("system"), true);
  assert.equal(isTheme("light"), true);
  assert.equal(isTheme("dark"), true);
  assert.equal(isTheme("default"), false);
  assert.equal(isTheme(""), false);
  assert.equal(isTheme(null), false);
  assert.equal(isTheme(undefined), false);
  assert.equal(isTheme(1), false);
});

test("THEMES lists Default, Light and Dark in order", () => {
  assert.deepEqual(
    THEMES.map((t) => [t.id, t.label]),
    [
      ["system", "Default"],
      ["light", "Light"],
      ["dark", "Dark"],
    ],
  );
});

test("applyDocumentTheme sets data-theme for light/dark and removes it for system", () => {
  const attrs = new Map<string, string>();
  const fakeRoot = {
    setAttribute(name: string, value: string) {
      attrs.set(name, value);
    },
    removeAttribute(name: string) {
      attrs.delete(name);
    },
  } as unknown as HTMLElement;

  applyDocumentTheme("dark", fakeRoot);
  assert.equal(attrs.get("data-theme"), "dark");

  applyDocumentTheme("light", fakeRoot);
  assert.equal(attrs.get("data-theme"), "light");

  applyDocumentTheme("system", fakeRoot);
  assert.equal(attrs.has("data-theme"), false);
});
