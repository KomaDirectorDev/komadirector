// Every editor draft in a workspace that belongs to a gap or timeline item must declare `about` metadata
// so segmentation checks (`hasDraftAbout`) never drop unsaved input on cuts being replaced (issue #70).
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import ts from "typescript";

const UI_SRC = path.resolve(import.meta.dirname, "../../src");

/** Draft registrations that are explicitly not scoped to a gap or timeline item. */
const ALLOW_WITHOUT_ABOUT = new Set([
  "assistant/useAssistantDraft.ts",
  "workspaces/arrange/PageSplitView.tsx",
]);

function walkTsFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkTsFiles(full));
    else if (/\.(ts|tsx)$/.test(entry.name)) out.push(full);
  }
  return out;
}

function hasAboutProperty(arg: ts.Expression | undefined): boolean {
  if (!arg || !ts.isObjectLiteralExpression(arg)) return false;
  return arg.properties.some(
    (prop) =>
      (ts.isPropertyAssignment(prop) || ts.isShorthandPropertyAssignment(prop)) &&
      ts.isIdentifier(prop.name) &&
      prop.name.text === "about",
  );
}

test("every gap or timeline editor's useProjectDraft and usePluginWork supplies `about` metadata", () => {
  const missing: string[] = [];
  const seenAllowlisted = new Set<string>();

  for (const file of walkTsFiles(UI_SRC)) {
    const rel = path.relative(UI_SRC, file).replace(/\\/g, "/");
    const source = fs.readFileSync(file, "utf8");
    const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, file.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS);

    const visit = (node: ts.Node) => {
      if (ts.isCallExpression(node) && ts.isIdentifier(node.expression)) {
        const name = node.expression.text;
        const { line } = sf.getLineAndCharacterOfPosition(node.getStart(sf));
        if (name === "useProjectDraft") {
          if (ALLOW_WITHOUT_ABOUT.has(rel)) {
            seenAllowlisted.add(rel);
          } else if (!hasAboutProperty(node.arguments[1])) {
            missing.push(`${rel}:${line + 1} useProjectDraft is missing \`about\``);
          }
        } else if (name === "usePluginWork") {
          const arg = node.arguments[0];
          if (!arg || (ts.isArrayLiteralExpression(arg) && arg.elements.length === 0)) {
            missing.push(`${rel}:${line + 1} usePluginWork is missing a non-empty \`about\` list`);
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(sf);
  }

  assert.deepEqual(missing, [], `Editors missing draft \`about\` metadata:\n${missing.join("\n")}`);
  assert.deepEqual(
    [...seenAllowlisted].sort(),
    [...ALLOW_WITHOUT_ABOUT].sort(),
    "ALLOW_WITHOUT_ABOUT must match the actual non-gap/non-timeline draft files",
  );
});
