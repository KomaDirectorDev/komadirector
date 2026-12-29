/**
 * Symbol-level TypeScript doc-comment checker for pull-request diffs.
 *
 * Compares base and head TypeScript ASTs to find newly added or modified exported declarations
 * (including default-exported interfaces, declarations exported via later `export { ... }` or
 * `export default Name`, exported constants, and public class methods), runs `eslint-plugin-jsdoc`
 * with `noInlineConfig: true`, rejects inline `eslint-disable` suppressions for JSDoc rules, and
 * never flags untouched sibling declarations in edited files.
 */
import { ESLint } from "eslint";
import path from "node:path";
import process from "node:process";
import ts from "typescript";

/** Descriptor for one exported TypeScript symbol extracted from a source file. */
export interface ExportedSymbol {
  /** Stable symbol key within the file (e.g. `foo`, `Box`, `Box.value`, `default`). */
  key: string;
  /** Human-readable declaration kind (e.g. `function`, `class`, `interface`, `const`). */
  kind: string;
  /** Normalized source fingerprint used to detect edits between base and head revisions. */
  fingerprint: string;
  /** 1-based line where the symbol's leading JSDoc (or declaration) begins. */
  commentStartLine: number;
  /** 1-based line where the declaration itself begins. */
  declStartLine: number;
  /** 1-based line where the declaration header ends (used to map ESLint diagnostics). */
  headerEndLine: number;
  /** 1-based line where the full declaration ends. */
  declEndLine: number;
  /** Whether a non-empty `/** ... * /` JSDoc comment immediately precedes the declaration. */
  hasJsDoc: boolean;
}

/** Input payload for checking a single changed TypeScript file. */
export interface TsFileCheckInput {
  /** File path relative to `app/` (POSIX separators). */
  filePath: string;
  /** File contents at the base revision, or `null` for newly added files. */
  baseSource: string | null;
  /** File contents at the head revision. */
  headSource: string;
}

/** One reported TypeScript doc-comment violation. */
export interface TsDocViolation {
  /** File path relative to `app/`. */
  filePath: string;
  /** 1-based line number of the violation. */
  line: number;
  /** Rule identifier (e.g. `jsdoc/require-jsdoc`, `no-jsdoc-disable`). */
  ruleId: string;
  /** Exported symbol key associated with the violation, or `<file>` for file-level directives. */
  symbol: string;
  /** Actionable human-readable diagnostic message. */
  message: string;
}

const APP_ROOT = path.resolve(import.meta.dirname, "..");
const DOCS_ESLINT_CONFIG = path.join(APP_ROOT, "eslint.docs.config.ts");

function scriptKindFor(filePath: string): ts.ScriptKind {
  return filePath.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
}

function hasModifier(node: ts.Node, kind: ts.SyntaxKind): boolean {
  if (!ts.canHaveModifiers(node)) return false;
  return (ts.getModifiers(node) ?? []).some((m) => m.kind === kind);
}

function normalizeText(text: string): string {
  return text
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((line) => line.trim())
    .join("\n")
    .trim();
}

function getAttachedJsDocRange(sf: ts.SourceFile, sourceText: string, node: ts.Node): ts.CommentRange | null {
  const ranges = ts.getLeadingCommentRanges(sourceText, node.pos) ?? [];
  const jsdocs = ranges.filter((r) => {
    if (r.kind !== ts.SyntaxKind.MultiLineCommentTrivia) return false;
    const raw = sourceText.slice(r.pos, r.end);
    return raw.startsWith("/**") && !raw.startsWith("/***");
  });
  if (jsdocs.length === 0) return null;
  const last = jsdocs[jsdocs.length - 1]!;
  // Only count a JSDoc directly attached to this declaration (no other comments and no blank line after it,
  // so a file-level header comment separated by a blank line is not treated as the first export's JSDoc).
  const between = sourceText.slice(last.end, node.getStart(sf)).replace(/\r\n?/g, "\n");
  if (between.trim().length > 0) return null;
  if ((between.match(/\n/g) ?? []).length > 1) return null;
  return last;
}

function hasNonEmptyJsDoc(sf: ts.SourceFile, sourceText: string, node: ts.Node): boolean {
  const attached = getAttachedJsDocRange(sf, sourceText, node);
  if (!attached) return false;
  const body = sourceText
    .slice(attached.pos + 3, attached.end - 2)
    .replace(/^\s*\*\s?/gm, "")
    .trim();
  return body.length > 0;
}

function lineOf(sf: ts.SourceFile, pos: number): number {
  return sf.getLineAndCharacterOfPosition(pos).line + 1;
}

function commentStartLine(sf: ts.SourceFile, sourceText: string, node: ts.Node): number {
  const attached = getAttachedJsDocRange(sf, sourceText, node);
  const pos = attached ? attached.pos : node.getStart(sf);
  return lineOf(sf, pos);
}

function leadingJsDocText(sf: ts.SourceFile, sourceText: string, node: ts.Node): string {
  const attached = getAttachedJsDocRange(sf, sourceText, node);
  return attached ? sourceText.slice(attached.pos, attached.end) : "";
}

function classHeaderFingerprint(sf: ts.SourceFile, sourceText: string, cls: ts.ClassDeclaration): string {
  // Exclude method/accessor/property members so editing one method does not mark the untouched class header changed.
  const openBrace = cls.getText(sf).indexOf("{");
  const header = openBrace >= 0 ? cls.getText(sf).slice(0, openBrace) : cls.getText(sf);
  return normalizeText(`${leadingJsDocText(sf, sourceText, cls)}\n${header}`);
}

function classHeaderEndLine(sf: ts.SourceFile, cls: ts.ClassDeclaration): number {
  const text = cls.getText(sf);
  const openBrace = text.indexOf("{");
  const endOffset = openBrace >= 0 ? cls.getStart(sf) + openBrace : cls.getStart(sf);
  return lineOf(sf, endOffset);
}

function declHeaderEndLine(sf: ts.SourceFile, node: ts.Node): number {
  if (ts.isClassDeclaration(node)) return classHeaderEndLine(sf, node);
  if (
    ts.isFunctionDeclaration(node) ||
    ts.isMethodDeclaration(node) ||
    ts.isGetAccessorDeclaration(node) ||
    ts.isSetAccessorDeclaration(node)
  ) {
    if (node.body) return lineOf(sf, node.body.getStart(sf));
  }
  return lineOf(sf, node.getStart(sf));
}

function memberKeyName(sf: ts.SourceFile, name: ts.PropertyName | undefined): string | null {
  if (!name) return null;
  if (ts.isPrivateIdentifier(name)) return null;
  if (ts.isIdentifier(name) || ts.isStringLiteral(name) || ts.isNumericLiteral(name)) {
    return name.text;
  }
  return name.getText(sf);
}

function collectBindingNames(name: ts.BindingName, out: string[]): void {
  if (ts.isIdentifier(name)) {
    out.push(name.text);
    return;
  }
  for (const el of name.elements) {
    if (ts.isBindingElement(el)) collectBindingNames(el.name, out);
  }
}

/**
 * Extract all exported declarations (including public class members and later `export {}` exports)
 * from a TypeScript source file.
 *
 * Static and instance class members (and getters/setters) receive distinct identities, and each
 * key keeps an array of declarations so declaration merging or overloads never overwrite earlier
 * symbols.
 *
 * @param sourceText - Full TypeScript source text.
 * @param filePath - File path (used to choose TS vs TSX parsing).
 * @returns Map from stable symbol key to all matching exported declarations.
 */
export function extractExportedSymbols(sourceText: string, filePath: string): Map<string, ExportedSymbol[]> {
  const sf = ts.createSourceFile(filePath, sourceText, ts.ScriptTarget.Latest, true, scriptKindFor(filePath));
  const exportedLocals = new Set<string>();

  // Pass 1: gather local identifiers exported via `export { a, b as c }` or `export default Name`.
  for (const stmt of sf.statements) {
    if (ts.isExportDeclaration(stmt) && !stmt.moduleSpecifier && stmt.exportClause && ts.isNamedExports(stmt.exportClause)) {
      for (const spec of stmt.exportClause.elements) {
        const local = spec.propertyName ? spec.propertyName.text : spec.name.text;
        exportedLocals.add(local);
      }
    } else if (ts.isExportAssignment(stmt) && !stmt.isExportEquals && ts.isIdentifier(stmt.expression)) {
      exportedLocals.add(stmt.expression.text);
    }
  }

  const symbols = new Map<string, ExportedSymbol[]>();
  const addSymbol = (key: string, kind: string, node: ts.Node, fingerprint?: string): void => {
    const declStartLine = lineOf(sf, node.getStart(sf));
    const declEndLine = lineOf(sf, node.getEnd());
    const list = symbols.get(key) ?? [];
    list.push({
      key,
      kind,
      fingerprint: fingerprint ?? normalizeText(`${leadingJsDocText(sf, sourceText, node)}\n${node.getText(sf)}`),
      commentStartLine: commentStartLine(sf, sourceText, node),
      declStartLine,
      headerEndLine: declHeaderEndLine(sf, node),
      declEndLine,
      hasJsDoc: hasNonEmptyJsDoc(sf, sourceText, node),
    });
    symbols.set(key, list);
  };

  // Pass 2: collect all directly exported or locally re-exported top-level declarations.
  const declaredLocals = new Set<string>();
  for (const stmt of sf.statements) {
    const isDirectExport = hasModifier(stmt, ts.SyntaxKind.ExportKeyword);

    if (ts.isFunctionDeclaration(stmt)) {
      const name = stmt.name?.text;
      if (name) declaredLocals.add(name);
      if (isDirectExport || (name !== undefined && exportedLocals.has(name))) {
        addSymbol(name ?? "default", "function", stmt);
      }
    } else if (ts.isClassDeclaration(stmt)) {
      const name = stmt.name?.text;
      if (name) declaredLocals.add(name);
      if (isDirectExport || (name !== undefined && exportedLocals.has(name))) {
        const clsKey = name ?? "default";
        addSymbol(clsKey, "class", stmt, classHeaderFingerprint(sf, sourceText, stmt));
        for (const member of stmt.members) {
          if (
            ts.isConstructorDeclaration(member) ||
            hasModifier(member, ts.SyntaxKind.PrivateKeyword) ||
            hasModifier(member, ts.SyntaxKind.ProtectedKeyword)
          ) {
            continue;
          }
          const isStatic = hasModifier(member, ts.SyntaxKind.StaticKeyword);
          const scopePrefix = isStatic ? `${clsKey}.static` : clsKey;
          if (ts.isMethodDeclaration(member)) {
            const mName = memberKeyName(sf, member.name);
            if (mName) addSymbol(`${scopePrefix}.${mName}`, isStatic ? "static method" : "method", member);
          } else if (ts.isGetAccessorDeclaration(member)) {
            const mName = memberKeyName(sf, member.name);
            if (mName) addSymbol(`${scopePrefix}.${mName}`, isStatic ? "static getter" : "getter", member);
          } else if (ts.isSetAccessorDeclaration(member)) {
            const mName = memberKeyName(sf, member.name);
            if (mName) addSymbol(`${scopePrefix}.${mName} (setter)`, isStatic ? "static setter" : "setter", member);
          }
        }
      }
    } else if (ts.isInterfaceDeclaration(stmt)) {
      const name = stmt.name.text;
      declaredLocals.add(name);
      if (isDirectExport || exportedLocals.has(name)) {
        addSymbol(name, "interface", stmt);
      }
    } else if (ts.isTypeAliasDeclaration(stmt)) {
      const name = stmt.name.text;
      declaredLocals.add(name);
      if (isDirectExport || exportedLocals.has(name)) {
        addSymbol(name, "type", stmt);
      }
    } else if (ts.isEnumDeclaration(stmt)) {
      const name = stmt.name.text;
      declaredLocals.add(name);
      if (isDirectExport || exportedLocals.has(name)) {
        addSymbol(name, "enum", stmt);
      }
    } else if (ts.isVariableStatement(stmt)) {
      const names: string[] = [];
      for (const decl of stmt.declarationList.declarations) {
        collectBindingNames(decl.name, names);
      }
      for (const n of names) declaredLocals.add(n);
      for (const decl of stmt.declarationList.declarations) {
        const declNames: string[] = [];
        collectBindingNames(decl.name, declNames);
        const exported = isDirectExport || declNames.some((n) => exportedLocals.has(n));
        if (!exported) continue;
        const targetNames = isDirectExport ? declNames : declNames.filter((n) => exportedLocals.has(n));
        for (const n of targetNames) {
          addSymbol(
            n,
            "const",
            stmt,
            normalizeText(`${leadingJsDocText(sf, sourceText, stmt)}\n${decl.getText(sf)}`),
          );
        }
      }
    } else if (ts.isExportAssignment(stmt) && !stmt.isExportEquals) {
      if (!ts.isIdentifier(stmt.expression) || !declaredLocals.has(stmt.expression.text)) {
        addSymbol("default", "export", stmt);
      }
    }
  }

  return symbols;
}

/**
 * Determine which exported symbols in `headSource` are new or modified compared to `baseSource`.
 *
 * @param baseSource - Base revision file contents, or `null` for a newly added file.
 * @param headSource - Head revision file contents.
 * @param filePath - File path (used for TS vs TSX parsing).
 * @returns List of new or modified exported symbols in `headSource`.
 */
export function findChangedExportedSymbols(
  baseSource: string | null,
  headSource: string,
  filePath: string,
): ExportedSymbol[] {
  const headSymbols = extractExportedSymbols(headSource, filePath);
  if (baseSource === null) {
    return [...headSymbols.values()].flat();
  }
  const baseSymbols = extractExportedSymbols(baseSource, filePath);
  const changed: ExportedSymbol[] = [];
  for (const [key, headList] of headSymbols) {
    const baseFingerprints = new Map<string, number>();
    for (const baseSym of baseSymbols.get(key) ?? []) {
      baseFingerprints.set(baseSym.fingerprint, (baseFingerprints.get(baseSym.fingerprint) ?? 0) + 1);
    }
    for (const headSym of headList) {
      const remaining = baseFingerprints.get(headSym.fingerprint) ?? 0;
      if (remaining > 0) {
        baseFingerprints.set(headSym.fingerprint, remaining - 1);
      } else {
        changed.push(headSym);
      }
    }
  }
  return changed;
}

const DISABLE_DIRECTIVE_RE = /\beslint-disable(?:-next-line|-line)?\b([^\n*]*)/;

function isJsdocSuppression(commentText: string): boolean {
  const match = DISABLE_DIRECTIVE_RE.exec(commentText);
  if (!match) return false;
  const rest = (match[1] ?? "").replace(/--.*$/, "").trim();
  if (rest.length === 0) return true; // Blanket eslint-disable suppresses jsdoc rules too.
  return /\bjsdoc(?:\/[\w-]+)?\b/.test(rest);
}

interface CommentHit {
  line: number;
  text: string;
}

function collectJsdocDisableComments(sourceText: string, filePath: string): CommentHit[] {
  const sf = ts.createSourceFile(filePath, sourceText, ts.ScriptTarget.Latest, true, scriptKindFor(filePath));
  const scanner = ts.createScanner(ts.ScriptTarget.Latest, false, ts.LanguageVariant.Standard, sourceText);
  const hits: CommentHit[] = [];
  let token = scanner.scan();
  while (token !== ts.SyntaxKind.EndOfFileToken) {
    if (token === ts.SyntaxKind.SingleLineCommentTrivia || token === ts.SyntaxKind.MultiLineCommentTrivia) {
      const text = scanner.getTokenText();
      if (isJsdocSuppression(text)) {
        hits.push({ line: lineOf(sf, scanner.getTokenPos()), text: normalizeText(text) });
      }
    }
    token = scanner.scan();
  }
  return hits;
}

/**
 * Check doc comments for one changed TypeScript file, enforcing rules only on new or modified
 * exported symbols and rejecting inline `eslint-disable` suppressions for JSDoc rules.
 *
 * @param input - File path plus base and head source strings.
 * @param eslint - Optional shared ESLint instance configured with `eslint.docs.config.ts`.
 * @returns Array of violations found on new or modified exported symbols.
 */
export async function checkTypeScriptFileDocs(
  input: TsFileCheckInput,
  eslint?: ESLint,
): Promise<TsDocViolation[]> {
  const linter =
    eslint ??
    new ESLint({
      cwd: APP_ROOT,
      overrideConfigFile: DOCS_ESLINT_CONFIG,
    });

  if (await linter.isPathIgnored(input.filePath)) {
    return [];
  }

  const changed = findChangedExportedSymbols(input.baseSource, input.headSource, input.filePath);
  const violations: TsDocViolation[] = [];

  // Flag newly added blanket or jsdoc-specific eslint-disable directives anywhere in the file,
  // plus any disable directive attached to a changed symbol.
  const headDisables = collectJsdocDisableComments(input.headSource, input.filePath);
  const baseDisableTexts = new Map<string, number>();
  if (input.baseSource !== null) {
    for (const hit of collectJsdocDisableComments(input.baseSource, input.filePath)) {
      baseDisableTexts.set(hit.text, (baseDisableTexts.get(hit.text) ?? 0) + 1);
    }
  }
  for (const hit of headDisables) {
    const prevCount = baseDisableTexts.get(hit.text) ?? 0;
    const onChanged = changed.find((s) => hit.line >= Math.max(1, s.commentStartLine - 1) && hit.line <= s.declEndLine);
    if (prevCount > 0 && !onChanged) {
      baseDisableTexts.set(hit.text, prevCount - 1);
      continue;
    }
    violations.push({
      filePath: input.filePath,
      line: hit.line,
      ruleId: "no-jsdoc-disable",
      symbol: onChanged?.key ?? "<file>",
      message: "Inline eslint-disable comments cannot suppress JSDoc doc-comment checks.",
    });
  }

  if (changed.length === 0) {
    return violations;
  }

  const [lintResult] = await linter.lintText(input.headSource, {
    filePath: input.filePath,
    warnIgnored: false,
  });

  const reportedSymbols = new Set<string>();
  if (lintResult) {
    for (const msg of lintResult.messages) {
      if (msg.fatal) {
        violations.push({
          filePath: input.filePath,
          line: msg.line,
          ruleId: "parse-error",
          symbol: "<file>",
          message: msg.message,
        });
        continue;
      }
      if (!msg.ruleId || !msg.ruleId.startsWith("jsdoc/")) continue;
      const owners = changed.filter((s) => msg.line >= s.commentStartLine && msg.line <= s.headerEndLine);
      if (owners.length === 0) continue;
      // Pick the narrowest matching declaration (e.g. a member rather than an enclosing class).
      owners.sort((a, b) => a.headerEndLine - a.commentStartLine - (b.headerEndLine - b.commentStartLine));
      const owner = owners[0]!;
      reportedSymbols.add(`${owner.key}:${owner.declStartLine}:${msg.ruleId}`);
      violations.push({
        filePath: input.filePath,
        line: msg.line,
        ruleId: msg.ruleId,
        symbol: owner.key,
        message: msg.message,
      });
    }
  }

  // Ensure every changed exported symbol form (including later `export { Foo }`, `export default interface`,
  // and exported constants) has a non-empty JSDoc comment even when ESLint AST selectors do not visit it.
  for (const sym of changed) {
    if (!sym.hasJsDoc && !reportedSymbols.has(`${sym.key}:${sym.declStartLine}:jsdoc/require-jsdoc`)) {
      violations.push({
        filePath: input.filePath,
        line: sym.declStartLine,
        ruleId: "jsdoc/require-jsdoc",
        symbol: sym.key,
        message: `Missing JSDoc comment on exported ${sym.kind} '${sym.key}'.`,
      });
    }
  }

  return violations.sort((a, b) => a.line - b.line || a.symbol.localeCompare(b.symbol));
}

async function runCli(): Promise<number> {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  const raw = Buffer.concat(chunks).toString("utf8").trim();
  const inputs: TsFileCheckInput[] = raw ? (JSON.parse(raw) as TsFileCheckInput[]) : [];
  const linter = new ESLint({
    cwd: APP_ROOT,
    overrideConfigFile: DOCS_ESLINT_CONFIG,
  });
  const allViolations: TsDocViolation[] = [];
  for (const item of inputs) {
    allViolations.push(...(await checkTypeScriptFileDocs(item, linter)));
  }
  process.stdout.write(`${JSON.stringify(allViolations)}\n`);
  return allViolations.length > 0 ? 1 : 0;
}

if (import.meta.url === `file://${process.argv[1]?.replace(/\\/g, "/")}` || process.argv.includes("--stdin-json")) {
  process.exitCode = await runCli();
}
