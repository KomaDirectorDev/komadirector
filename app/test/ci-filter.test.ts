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

// By its folder, a shell test runs in exactly one place: test/unit/ on every pull request (test:coverage), test/ itself
// with the Electron suites (test:electron).
test("every shell test file is in a folder that a script runs, and only those that start the app wait for the Electron suites", async () => {
  const tests: string[] = [];
  for await (const file of glob("shell-electron/test/**/*.test.ts", { cwd: app })) tests.push(file.replaceAll("\\", "/"));
  assert.ok(tests.length > 0);
  assert.deepEqual(tests.filter((file) => !/^shell-electron\/test\/(unit\/)?[^/]+$/.test(file)), [], "no script runs these");
  const starting = new Set(all.get("shell-electron")!.filter(([, target]) => /^shell-electron\/test\/(launch|product-check)\.ts$/.test(target)).map(([file]) => file));
  assert.deepEqual(tests.filter((file) => !file.includes("/unit/") && !starting.has(file)), [], "these need no Electron: move them to test/unit/");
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
