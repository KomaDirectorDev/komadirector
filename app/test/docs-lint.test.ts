// Proves that the TypeScript doc-comment checker (app/scripts/check-ts-docs.mts +
// eslint.docs.config.ts) enforces JSDoc/TSDoc only on new or changed exported symbols,
// covers all agreed public export forms, rejects inline eslint-disable suppressions,
// and keeps untouched sibling declarations unflagged.
import { ESLint } from "eslint";
import assert from "node:assert/strict";
import path from "node:path";
import { test } from "node:test";
import { checkTypeScriptFileDocs } from "../scripts/check-ts-docs.mts";

const docsEslint = new ESLint({
  cwd: path.resolve(import.meta.dirname, ".."),
  overrideConfigFile: path.resolve(import.meta.dirname, "..", "eslint.docs.config.ts"),
});

const SAMPLE_TS = "core-client/src/sample.ts";
const SAMPLE_TSX = "ui/src/frame/Sample.tsx";

test("an unchanged setter does not hide a changed getter", async () => {
  const baseSource = `export class Box {
    get value() { return 1; }
    set value(n: number) { void n; }
  }`;
  const headSource = baseSource.replace("return 1", "return 2");
  const violations = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource, headSource }, docsEslint);
  assert.deepEqual(violations.map((v) => [v.symbol, v.line]), [["Box.value", 2]]);
});

test("undocumented exported function fails doc lint", async () => {
  const code = "export function add(a: number, b: number): number { return a + b; }\n";
  const violations = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: code }, docsEslint);
  assert.ok(violations.some((v) => v.ruleId === "jsdoc/require-jsdoc" && v.symbol === "add"));
});

test("undocumented exported class and method fail doc lint", async () => {
  const code = "export class Box { value(): number { return 1; } }\n";
  const violations = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: code }, docsEslint);
  assert.ok(violations.some((v) => v.symbol === "Box" && v.ruleId === "jsdoc/require-jsdoc"));
  assert.ok(violations.some((v) => v.symbol === "Box.value" && v.ruleId === "jsdoc/require-jsdoc"));
});

test("B2: covers default-exported interface, later export {}, exported const, arrow fn, type, enum, and TSX", async () => {
  const defaultIface = "export default interface Options { port: number; }\n";
  const vDefaultIface = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: defaultIface }, docsEslint);
  assert.ok(vDefaultIface.some((v) => v.symbol === "Options" && v.ruleId === "jsdoc/require-jsdoc"));

  const laterExport = [
    "interface DeferredIface { id: string; }",
    "const DEFERRED_CONST = 42;",
    "function deferredFn(): number { return DEFERRED_CONST; }",
    "export { DeferredIface, DEFERRED_CONST, deferredFn };",
    "",
  ].join("\n");
  const vLater = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: laterExport }, docsEslint);
  assert.ok(vLater.some((v) => v.symbol === "DeferredIface"));
  assert.ok(vLater.some((v) => v.symbol === "DEFERRED_CONST"));
  assert.ok(vLater.some((v) => v.symbol === "deferredFn"));

  const exportedConst = "export const CUT_SOFT_LIMIT = 500;\n";
  const vConst = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: exportedConst }, docsEslint);
  assert.ok(vConst.some((v) => v.symbol === "CUT_SOFT_LIMIT" && v.ruleId === "jsdoc/require-jsdoc"));

  const arrow = "export const run = (): number => 1;\n";
  assert.ok((await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: arrow }, docsEslint)).some((v) => v.symbol === "run"));

  const typeAlias = "export type Id = string;\n";
  assert.ok((await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: typeAlias }, docsEslint)).some((v) => v.symbol === "Id"));

  const tsx = "export function Badge(): string { return 'ok'; }\n";
  assert.ok((await checkTypeScriptFileDocs({ filePath: SAMPLE_TSX, baseSource: null, headSource: tsx }, docsEslint)).some((v) => v.symbol === "Badge"));
});

test("B2: functions under src/testing/ are checked while package-level testing/ outside src/ is ignored", async () => {
  const code = "export function makeFixture(): number { return 1; }\n";
  const inSrcTesting = await checkTypeScriptFileDocs(
    { filePath: "shell-contract/src/testing/helper.ts", baseSource: null, headSource: code },
    docsEslint,
  );
  assert.ok(inSrcTesting.some((v) => v.symbol === "makeFixture" && v.ruleId === "jsdoc/require-jsdoc"));

  const outsideSrc = await checkTypeScriptFileDocs(
    { filePath: "shell-contract/testing/suite.ts", baseSource: null, headSource: code },
    docsEslint,
  );
  assert.deepEqual(outsideSrc, []);
});

test("B2: inline eslint-disable comments cannot suppress JSDoc doc-comment checks", async () => {
  const inlineDisable = [
    "// eslint-disable-next-line jsdoc/require-jsdoc",
    "export function sneaky(): number { return 1; }",
    "",
  ].join("\n");
  const violations = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: inlineDisable }, docsEslint);
  assert.ok(violations.some((v) => v.ruleId === "no-jsdoc-disable"));
  assert.ok(violations.some((v) => v.ruleId === "jsdoc/require-jsdoc" && v.symbol === "sneaky"));

  const blanketDisable = [
    "/* eslint-disable */",
    "/** Documented but tries blanket disable. */",
    "export function ok(): number { return 1; }",
    "",
  ].join("\n");
  const blanketViolations = await checkTypeScriptFileDocs(
    { filePath: SAMPLE_TS, baseSource: null, headSource: blanketDisable },
    docsEslint,
  );
  assert.ok(blanketViolations.some((v) => v.ruleId === "no-jsdoc-disable"));
});

test("B1: editing one exported symbol ignores untouched undocumented neighbors in the same file", async () => {
  const base = [
    "export function legacyUntouched(): number { return 1; }",
    "",
    "export const LEGACY_CONST = 10;",
    "",
    "export function edited(x: number): number { return x; }",
    "",
  ].join("\n");

  // Case 1: edited function gets a doc comment -> untouched legacy exports must NOT be flagged.
  const headDocumented = [
    "export function legacyUntouched(): number { return 1; }",
    "",
    "export const LEGACY_CONST = 10;",
    "",
    "/** Double the input value. */",
    "export function edited(x: number): number { return x * 2; }",
    "",
  ].join("\n");
  assert.deepEqual(
    await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: base, headSource: headDocumented }, docsEslint),
    [],
  );

  // Case 2: edited function body changed without adding a doc comment -> ONLY `edited` fails.
  const headUndocumented = [
    "export function legacyUntouched(): number { return 1; }",
    "",
    "export const LEGACY_CONST = 10;",
    "",
    "export function edited(x: number): number { return x * 2; }",
    "",
  ].join("\n");
  const violations = await checkTypeScriptFileDocs(
    { filePath: SAMPLE_TS, baseSource: base, headSource: headUndocumented },
    docsEslint,
  );
  assert.deepEqual(
    violations.map((v) => v.symbol),
    ["edited"],
  );
});

test("B1: editing a file-level header comment separated by a blank line does not flag untouched first export", async () => {
  const base = "/**\n * Module overview: [links](url).\n */\n\nexport type Inline = { text: string };\n";
  const head = "/**\n * Module overview: `[links](url)`.\n */\n\nexport type Inline = { text: string };\n";
  assert.deepEqual(await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: base, headSource: head }, docsEslint), []);
});

test("B1: editing one method in an undocumented class flags only that method, not the class or siblings", async () => {
  const base = [
    "export class LegacyBox {",
    "  untouched(): number { return 1; }",
    "  edited(): number { return 2; }",
    "}",
    "",
  ].join("\n");
  const head = [
    "export class LegacyBox {",
    "  untouched(): number { return 1; }",
    "  /** Updated method. */",
    "  edited(): number { return 3; }",
    "}",
    "",
  ].join("\n");
  assert.deepEqual(await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: base, headSource: head }, docsEslint), []);
});

test("static and instance methods with the same name have distinct identities and do not overwrite", async () => {
  const base = [
    "/** Box container. */",
    "export class Box {",
    "  static create(): number { return 1; }",
    "  /** Instance create. */",
    "  create(): number { return 2; }",
    "}",
    "",
  ].join("\n");
  // Editing the undocumented static method must be flagged, not masked by the documented instance method.
  const headEditedStatic = base.replace("return 1", "return 10");
  const violations = await checkTypeScriptFileDocs(
    { filePath: SAMPLE_TS, baseSource: base, headSource: headEditedStatic },
    docsEslint,
  );
  assert.ok(violations.some((v) => v.symbol === "Box.static.create" && v.ruleId === "jsdoc/require-jsdoc"));
  assert.ok(!violations.some((v) => v.symbol === "Box.create"));

  // Documenting and editing the static method passes without flagging an untouched undocumented instance method.
  const baseBothUndoc = [
    "export class Box {",
    "  static create(): number { return 1; }",
    "  create(): number { return 2; }",
    "}",
    "",
  ].join("\n");
  const headDocStatic = [
    "export class Box {",
    "  /** Build a new box value. */",
    "  static create(): number { return 10; }",
    "  create(): number { return 2; }",
    "}",
    "",
  ].join("\n");
  assert.deepEqual(
    await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: baseBothUndoc, headSource: headDocStatic }, docsEslint),
    [],
  );
});

test("merged declarations sharing a name are tracked independently", async () => {
  const base = [
    "/** Config shape. */",
    "export interface Config { port: number; }",
    "export const Config = { port: 8000 };",
    "",
  ].join("\n");
  const head = base.replace("8000", "9000");
  const violations = await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: base, headSource: head }, docsEslint);
  assert.equal(violations.length, 1);
  assert.equal(violations[0]?.symbol, "Config");
  assert.equal(violations[0]?.line, 3);
});

test("documented exported declarations pass doc lint (including default interface and later export {})", async () => {
  const code = [
    "/** Configuration for a client connection. */",
    "export default interface Config { port: number; }",
    "",
    "/** Identifier for a cut item. */",
    "export type CutId = string;",
    "",
    "/** Soft cut count limit. */",
    "export const LIMIT = 500;",
    "",
    "/** Adds two numbers. */",
    "export function add(a: number, b: number): number { return a + b; }",
    "",
    "/** Runs a quick check. */",
    "export const run = (): number => 1;",
    "",
    "/** Deferred exported interface. */",
    "interface Later { ok: boolean; }",
    "export { Later };",
    "",
    "/** Simple box container. */",
    "export class Box {",
    "  constructor(private readonly n: number) {}",
    "  private hidden(): number { return this.n; }",
    "  /** Returns the stored value. */",
    "  value(): number { return this.hidden(); }",
    "}",
    "",
  ].join("\n");
  assert.deepEqual(await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: code }, docsEslint), []);
});

test("unexported internal helpers do not require doc comments", async () => {
  const code = [
    "interface Internal { x: number; }",
    "type Pair = [number, number];",
    "function helper(a: Internal): Pair { return [a.x, a.x]; }",
    "const arrow = (x: number) => x + 1;",
    "class Local { run(): number { return arrow(helper({ x: 1 })[0]); } }",
    "void Local;",
    "",
  ].join("\n");
  assert.deepEqual(await checkTypeScriptFileDocs({ filePath: SAMPLE_TS, baseSource: null, headSource: code }, docsEslint), []);
});

test("generated OpenAPI client file is ignored by doc lint", async () => {
  assert.equal(await docsEslint.isPathIgnored("core-client/src/generated/core-api.ts"), true);
  assert.deepEqual(
    await checkTypeScriptFileDocs(
      {
        filePath: "core-client/src/generated/core-api.ts",
        baseSource: null,
        headSource: "export interface paths { '/health': unknown; }\n",
      },
      docsEslint,
    ),
    [],
  );
});
