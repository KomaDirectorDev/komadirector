// Proves that the shell boundary lint rules in eslint.config.ts fire (app/AGENTS.md, "Shell boundary"), and the one
// that keeps `route.fetch()` out of the tests.
import { ESLint } from "eslint";
import assert from "node:assert/strict";
import { glob, readFile } from "node:fs/promises";
import path from "node:path";
import { test } from "node:test";

const eslint = new ESLint({ cwd: path.resolve(import.meta.dirname, "..") });

/** Lints `code` as if it lived at `file` (relative to app/) and returns the rule IDs that fired. */
async function rules(file: string, code: string): Promise<string[]> {
  const [result] = await eslint.lintText(code, { filePath: file });
  assert.ok(result, "no lint result");
  const fatal = result.messages.filter((m) => m.fatal);
  assert.deepEqual(fatal, [], "parse error");
  return result.messages.map((m) => m.ruleId ?? "");
}

const COMPONENT = "ui/src/workspaces/Arrange.tsx";
const ADAPTER = "ui/src/shell/electron.ts";

const forbiddenInUi: [string, string, string][] = [
  ["electron import", 'import { ipcRenderer } from "electron";\nipcRenderer.send("x");\n', "no-restricted-imports"],
  ["tauri import", 'import { invoke } from "@tauri-apps/api/core";\nvoid invoke("x");\n', "no-restricted-imports"],
  ["shell-electron import", 'import x from "@komadirector/shell-electron";\nconsole.log(x);\n', "no-restricted-imports"],
  ["node builtin", 'import fs from "node:fs";\nconsole.log(fs);\n', "no-restricted-imports"],
  ["bare node builtin", 'import path from "path";\nconsole.log(path);\n', "no-restricted-imports"],
  ["process global", "console.log(process.env.HOME);\n", "no-restricted-globals"],
  ["require", 'const x = require("y");\nconsole.log(x);\n', "no-restricted-globals"],
  ["localStorage", 'localStorage.setItem("k", "v");\n', "no-restricted-globals"],
  ["window.localStorage", 'window.localStorage.setItem("k", "v");\n', "no-restricted-properties"],
  ["document.cookie", 'document.cookie = "a=b";\n', "no-restricted-properties"],
  ["drag region", 'export const s = { WebkitAppRegion: "drag" };\nconsole.log("-webkit-app-region");\n', "no-restricted-syntax"],
];

for (const [name, code, rule] of forbiddenInUi) {
  test(`UI component: ${name} is an error`, async () => {
    assert.ok((await rules(COMPONENT, code)).includes(rule));
  });
  test(`shell adapter: ${name} is still an error`, async () => {
    assert.ok((await rules(ADAPTER, code)).includes(rule));
  });
}

const forbiddenOutsideAdapter: [string, string, string][] = [
  ["injected bridge", "void window.komaDirectorShell.invoke(\"app.info\");\n", "no-restricted-syntax"],
  ["computed bridge access", 'console.log(globalThis["__TAURI__"]);\n', "no-restricted-syntax"],
  ["bridge as a global", "console.log(__TAURI_INTERNALS__);\n", "no-restricted-globals"],
  ["window.electron", "console.log(window.electron);\n", "no-restricted-syntax"],
  ["contract import", 'import { BRIDGE_KEY } from "@komadirector/shell-contract";\nconsole.log(BRIDGE_KEY);\n', "no-restricted-imports"],
  ["mock import", 'import { createMockShell } from "@komadirector/shell-mock";\ncreateMockShell();\n', "no-restricted-imports"],
];

for (const [name, code, rule] of forbiddenOutsideAdapter) {
  test(`UI component: ${name} is an error`, async () => {
    assert.ok((await rules(COMPONENT, code)).includes(rule));
  });
  test(`shell adapter: ${name} is allowed`, async () => {
    assert.ok(!(await rules(ADAPTER, code)).includes(rule));
  });
}

test("browser packages may not import electron or Node", async () => {
  for (const file of ["core-client/src/x.ts", "shell-contract/src/x.ts", "shell-mock/src/x.ts", "timeline-frame/src/x.ts", "render-webcodecs/src/page.ts"]) {
    assert.ok((await rules(file, 'import { app } from "electron";\nconsole.log(app);\n')).includes("no-restricted-imports"));
    assert.ok((await rules(file, 'import fs from "node:fs";\nconsole.log(fs);\n')).includes("no-restricted-imports"));
  }
});

test("UI stylesheets do not define custom title-bar drag regions", async () => {
  const app = path.resolve(import.meta.dirname, "..");
  for await (const file of glob("ui/src/**/*.css", { cwd: app })) {
    const css = await readFile(path.join(app, file), "utf8");
    assert.doesNotMatch(css.replace(/\/\*[\s\S]*?\*\//g, ""), /-webkit-app-region\s*:/i, file);
  }
});

test("the render runtime's main process may use electron and Node", async () => {
  const code = 'import { app } from "electron";\nimport path from "node:path";\nconsole.log(app, path, process.platform);\n';
  assert.deepEqual(await rules("render-webcodecs/src/main.ts", code), []);
});

test("the UI never imports the render runtime (rule 9), but may use the shared frame drawing", async () => {
  const runtime = 'import x from "@komadirector/render-webcodecs";\nconsole.log(x);\n';
  assert.ok((await rules(COMPONENT, runtime)).includes("no-restricted-imports"));
  const shared = 'import { drawTimelineFrame } from "@komadirector/timeline-frame";\nconsole.log(drawTimelineFrame);\n';
  assert.deepEqual(await rules(COMPONENT, shared), []);
});

test("shell-electron may use electron and Node", async () => {
  const code = 'import { app } from "electron";\nimport path from "node:path";\nconsole.log(app, path, process.platform);\n';
  assert.deepEqual(await rules("shell-electron/src/x.ts", code), []);
});

test("UI component using the shell entry point is clean", async () => {
  const code = 'import { getShell } from "../shell/index.ts";\nexport const info = () => getShell().invoke("app.info");\n';
  assert.deepEqual(await rules(COMPONENT, code), []);
});

test("tests send a held request on with fetchRoute, never with route.fetch()", async () => {
  const direct = "export const f = (held: { fetch(): Promise<unknown> }) => held.fetch();\n";
  for (const file of ["ui/test/e2e/x.test.ts", "ui/test/e2e/x.ts", "shell-electron/test/x.test.ts", "test/x.ts"]) {
    assert.ok((await rules(file, direct)).includes("no-restricted-syntax"), file);
  }
  assert.deepEqual(await rules("test/fetch-route.ts", direct), []);
  const context = 'export const f = (page: { request: { fetch(url: string): Promise<unknown> } }) => page.request.fetch("/x");\n';
  assert.deepEqual(await rules("ui/test/e2e/x.test.ts", context), [], "a request context holds no page's request");
  assert.deepEqual(await rules("ui/test/e2e/x.test.ts", 'void fetch("/x");\nvoid globalThis.fetch("/x");\n'), []);
});
