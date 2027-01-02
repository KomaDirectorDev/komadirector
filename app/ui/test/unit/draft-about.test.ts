// Every editor draft in a workspace that belongs to a gap or timeline item must declare `about` metadata
// so segmentation checks (`hasDraftAbout`) never drop unsaved input on cuts being replaced (issue #70).
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import ts from "typescript";

const UI_SRC = path.resolve(import.meta.dirname, "../../src");

/** Exact count of `useProjectDraft` calls per file that are explicitly not scoped to a gap or timeline item. */
const ALLOW_WITHOUT_ABOUT = new Map<string, number>([
  ["assistant/useAssistantDraft.ts", 5],
  ["workspaces/arrange/PageSplitView.tsx", 1],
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

function isNonEmptyAboutValue(expr: ts.Expression): boolean {
  if (ts.isIdentifier(expr) && expr.text === "undefined") return false;
  if (ts.isArrayLiteralExpression(expr) && expr.elements.length === 0) return false;
  return true;
}

function hasValidAboutProperty(arg: ts.Expression | undefined): boolean {
  if (!arg || !ts.isObjectLiteralExpression(arg)) return false;
  for (const prop of arg.properties) {
    if (ts.isShorthandPropertyAssignment(prop) && prop.name.text === "about") return true;
    if (ts.isPropertyAssignment(prop) && ts.isIdentifier(prop.name) && prop.name.text === "about") {
      return isNonEmptyAboutValue(prop.initializer);
    }
  }
  return false;
}

test("every gap or timeline editor's useProjectDraft and usePluginWork supplies non-empty `about` metadata", () => {
  const missing: string[] = [];
  const allowCounts = new Map<string, number>();

  for (const file of walkTsFiles(UI_SRC)) {
    const rel = path.relative(UI_SRC, file).replace(/\\/g, "/");
    const source = fs.readFileSync(file, "utf8");
    const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, file.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS);

    const visit = (node: ts.Node) => {
      if (ts.isCallExpression(node) && ts.isIdentifier(node.expression)) {
        const name = node.expression.text;
        const { line } = sf.getLineAndCharacterOfPosition(node.getStart(sf));
        if (name === "useProjectDraft") {
          if (!hasValidAboutProperty(node.arguments[1])) {
            if (ALLOW_WITHOUT_ABOUT.has(rel)) {
              allowCounts.set(rel, (allowCounts.get(rel) ?? 0) + 1);
            } else {
              missing.push(`${rel}:${line + 1} useProjectDraft is missing non-empty \`about\``);
            }
          }
        } else if (name === "usePluginWork") {
          const arg = node.arguments[0];
          if (!arg || !isNonEmptyAboutValue(arg)) {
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
    [...allowCounts.entries()].sort(),
    [...ALLOW_WITHOUT_ABOUT.entries()].sort(),
    "ALLOW_WITHOUT_ABOUT must match the exact file and call count of non-gap/non-timeline drafts",
  );
});
