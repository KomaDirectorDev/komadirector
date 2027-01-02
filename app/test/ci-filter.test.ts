// The imports that CI's change filter relies on (.github/scripts/ci-changes.py): it skips a
// package's long suite when a change touches only files that suite cannot load. If a test here fails,
// widen the matching rule in that script (and its table in core/tests/test_ci_changes.py) too.
import assert from "node:assert/strict";
import { glob, readFile } from "node:fs/promises";
import path from "node:path";
import { test } from "node:test";

const app = path.resolve(import.meta.dirname, "..");
const SOURCE = /\.m?tsx?$/;

/** Every relative or @komadirector import in the package's own files, as [file, target], both relative to app/. */
async function imports(pkg: string): Promise<[string, string][]> {
  const found: [string, string][] = [];
  for await (const file of glob(`${pkg}/**/*`, { cwd: app, exclude: (name) => /(^|[\\/])(node_modules|dist)$/.test(name) })) {
    if (!SOURCE.test(file)) continue;
    const code = await readFile(path.join(app, file), "utf8");
    for (const match of code.matchAll(/(?:\bfrom|\bimport)\s*\(?\s*["']([^"']+)["']/g)) {
      const target = match[1]!;
      if (target.startsWith(".")) {
        found.push([file.replaceAll("\\", "/"), path.relative(app, path.resolve(app, path.dirname(file), target)).replaceAll("\\", "/")]);
      } else if (target.startsWith("@komadirector/")) {
        found.push([file.replaceAll("\\", "/"), target.slice("@komadirector/".length)]);
      }
    }
  }
  assert.ok(found.length > 0, `no imports found in ${pkg}`);
  return found;
}

const packages = ["core-client", "render-webcodecs", "shell-contract", "shell-electron", "shell-mock", "timeline-frame", "ui"];
const all = new Map(await Promise.all(packages.map(async (pkg) => [pkg, await imports(pkg)] as const)));
const crossing = [...all].flatMap(([pkg, list]) => list.filter(([, target]) => target !== pkg && !target.startsWith(`${pkg}/`)));

test("no package imports another package's tests", () => {
  assert.deepEqual(crossing.filter(([, target]) => /^[^/]+\/test\//.test(target)), []);
});

test("inside a package, only its tests import its tests", () => {
  const inside = [...all.values()].flat().filter(([file, target]) => /^[^/]+\/test\//.test(target) && !/^[^/]+\/test\//.test(file));
  assert.deepEqual(inside, []);
});

// A change to a unit test module runs no browser tests; any other file in ui/test/unit/ does.
test("the UI's browser tests import no unit test module", () => {
  const e2e = all.get("ui")!.filter(([file]) => file.startsWith("ui/test/e2e/"));
  assert.ok(e2e.length > 0);
  assert.deepEqual(e2e.filter(([, target]) => /^ui\/test\/unit\/.*\.test(\.ts)?$/.test(target)), []);
});

/** The shell's test files that start the app, directly in shell-electron/test/. They run only nightly or by hand. */
const ELECTRON_SUITES = `
  agent-ended-continue app-e2e app-record assistant-draft close-prompt close-prompt-jobs close-typed contract cross-feature
  e2e edit-menu export-save health-recovery kept-untitled logging memory native-dialogs offline-local-core product-check
  project-opening quit quit-unsaved-results save-as-agent-folder save-as-crash save-as-history save-as-progress save-error
  save-menu scenario secrets theme untitled-conversation-and-discard workflow-approval
`.trim().split(/\s+/).map((name) => `test/${name}.test.ts`);

test("every test file of the shell is run by exactly one of its two scripts, and the Electron suites are the listed ones", async () => {
  const cwd = path.join(app, "shell-electron");
  const find = async (pattern: string): Promise<string[]> => {
    const files: string[] = [];
    for await (const file of glob(pattern, { cwd, exclude: (name) => /(^|[\\/])(node_modules|dist)$/.test(name) })) files.push(file.replaceAll("\\", "/"));
    return files.sort();
  };
  const { scripts } = JSON.parse(await readFile(path.join(cwd, "package.json"), "utf8")) as { scripts: Record<string, string> };
  const run = async (script: string): Promise<string[]> => (await Promise.all([...scripts[script]!.matchAll(/"([^"]+\.test\.ts)"/g)].map((match) => find(match[1]!)))).flat().sort();
  const unit = await run("test:coverage");
  const electron = await run("test:electron:coverage");
  assert.deepEqual([...unit, ...electron].sort(), await find("**/*.test.ts"), "a test file is run by no script, or by both");
  assert.deepEqual(electron, [...ELECTRON_SUITES].sort(), "a test without Electron belongs in test/unit/; list a new Electron suite here");
  assert.deepEqual([await run("test"), await run("test:electron")], [unit, electron], "the scripts without coverage run the same files");
});

test("no package imports the UI", () => {
  assert.deepEqual(crossing.filter(([, target]) => /^ui(\/|$)/.test(target)), []);
});

test("other packages import only the shell's core.ts, and it imports no other shell file", async () => {
  const manifest = JSON.parse(await readFile(path.join(app, "shell-electron/package.json"), "utf8")) as { exports: unknown };
  assert.deepEqual(manifest.exports, { "./core": "./src/core.ts" });
  assert.deepEqual(crossing.filter(([, target]) => target.startsWith("shell-electron") && target !== "shell-electron/core"), []);
  const own = all.get("shell-electron")!.filter(([file, target]) => file === "shell-electron/src/core.ts" && target.startsWith("shell-electron/"));
  assert.deepEqual(own, []);
});
