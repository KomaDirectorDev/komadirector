import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { join } from "node:path";
import { test } from "node:test";
import postcss from "postcss";

const src = join(import.meta.dirname, "../../src");
const spacingProperty = /^(?:(?:row-|column-)?gap|(?:padding|margin)(?:-[\w-]+)?|border(?:-[\w-]+)?-radius|font(?:-size)?)$/;
const pixelValue = /(?:^|[^\w-])-?(?:\d+(?:\.\d+)?|\.\d+)px\b/i;

// The segmented control overlaps adjacent 1px borders; in the workspace switcher every button
// does, and the nav's 1px padding absorbs the first one's. The screen-reader utility clips to 1px.
const exceptions = new Set([
  "styles.css|.segmented button|margin-left|-1px",
  "styles.css|.workspace-switcher|padding-left|1px",
  "styles.css|.workspace-switcher button, .workspace-switcher button:first-child|margin-left|-1px",
  "styles.css|.visually-hidden|margin|-1px",
]);

test("UI spacing, typography and radius declarations use design tokens", async () => {
  const files = await readdir(src, { recursive: true });
  const violations: string[] = [];
  for (const file of files.filter((name) => name.endsWith(".css")).sort()) {
    const from = join(src, file);
    const css = postcss.parse(await readFile(from, "utf8"), { from });
    css.walkDecls((decl) => {
      if (!spacingProperty.test(decl.prop) || !pixelValue.test(decl.value)) return;
      const selector = decl.parent?.type === "rule" ? decl.parent.selector : "";
      if (exceptions.has(`${file}|${selector}|${decl.prop}|${decl.value}`)) return;
      violations.push(`${file}:${decl.source?.start?.line} ${decl.prop}: ${decl.value}`);
    });
  }
  assert.deepEqual(violations, []);
});
