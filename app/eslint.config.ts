// ESLint for every TypeScript package in app/. Besides the usual rules it enforces the shell boundary
// (app/AGENTS.md, "Shell boundary" rules 3 and 7): only ui/src/shell/ may reach a shell, the UI and the
// browser-side packages never use Node or a shell package, and nothing in the UI keeps state in web storage.
// test/boundary.test.ts proves that these rules fire.
import js from "@eslint/js";
import type { Linter } from "eslint";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import { builtinModules } from "node:module";
import tseslint from "typescript-eslint";

const SHELL_DIR = "ui/src/shell/**";
const BROWSER_CODE = [
  "ui/src/**/*.{ts,tsx}",
  "core-client/src/**/*.ts",
  "shell-contract/src/**/*.ts",
  "shell-mock/src/**/*.ts",
  "timeline-frame/src/**/*.ts",
  // The render runtime's page runs sandboxed in a browser context: no Node, no shell.
  "render-webcodecs/src/page.ts",
  "render-webcodecs/src/yuv.ts",
];

const nodeBuiltins = builtinModules.filter((m) => !m.startsWith("_"));
const SHELL_MESSAGE = "The UI reaches a shell only through ui/src/shell/ and the shell contract (app/AGENTS.md, Shell boundary rule 3).";

/** Imports no browser-side code may use, the shell adapter folder included. */
const browserImports = {
  paths: nodeBuiltins.map((name) => ({ name, message: "Browser code never uses Node modules (Shell boundary rule 3)." })),
  patterns: [
    { group: ["node:*"], message: "Browser code never uses Node modules (Shell boundary rule 3)." },
    { group: ["electron", "electron/*", "@tauri-apps/*"], message: "The UI depends on no shell package; shells implement the contract (Shell boundary rule 3)." },
    { group: ["@komadirector/shell-electron", "@komadirector/shell-electron/*"], message: SHELL_MESSAGE },
  ],
};

/** Outside ui/src/shell/: also no contract or mock imports (go through ui/src/shell/ instead). */
const uiImports = {
  paths: browserImports.paths,
  patterns: [
    ...browserImports.patterns,
    { group: ["@komadirector/shell-contract", "@komadirector/shell-mock", "@komadirector/shell-*"], message: `${SHELL_MESSAGE} Import from ui/src/shell/ instead.` },
    {
      group: ["@komadirector/render-*"],
      message: "The UI never renders; it asks the core (POST /timeline/export) (Shell boundary rule 9).",
    },
  ],
};

const STORAGE_MESSAGE = "No web storage for lasting state; use the core's app-settings API (Shell boundary rule 7).";
const storageGlobals = ["localStorage", "sessionStorage", "indexedDB"].map((name) => ({ name, message: STORAGE_MESSAGE }));
const storageProperties = [
  ...["localStorage", "sessionStorage", "indexedDB"].flatMap((property) =>
    ["window", "globalThis", "self"].map((object) => ({ object, property, message: STORAGE_MESSAGE })),
  ),
  { object: "document", property: "cookie", message: STORAGE_MESSAGE },
];

const nodeGlobals = ["process", "require", "module", "Buffer", "global", "__dirname", "__filename", "setImmediate"].map((name) => ({
  name,
  message: "Browser code never uses Node globals (Shell boundary rule 3).",
}));

/** Names a native shell injects into the page (our bridge, Electron conventions, Tauri). */
const BRIDGE_NAMES = "komaDirectorShell|electron|ipcRenderer|__TAURI__|__TAURI_INTERNALS__|__TAURI_IPC__";
const bridgeAccess = [
  { selector: `MemberExpression[property.name=/^(${BRIDGE_NAMES})$/]`, message: SHELL_MESSAGE },
  { selector: `MemberExpression[property.value=/^(${BRIDGE_NAMES})$/]`, message: SHELL_MESSAGE },
];
const bridgeGlobals = BRIDGE_NAMES.split("|").map((name) => ({ name, message: SHELL_MESSAGE }));

/** `route.fetch()` can use a connection that the core is just closing; the page's request is then never answered.
 *  Request contexts (`page.request`, `request`, `apiContext`) hold no page's request and are allowed. */
const routeFetch = {
  selector:
    "CallExpression[callee.property.name='fetch']" +
    ":not([callee.object.name=/^(globalThis|window|self|request|\\w*(Request|Context))$/]):not([callee.object.property.name='request'])",
  message: "Send a held request on with fetchRoute (app/test/fetch-route.ts), not route.fetch(): the core may just be closing the kept connection.",
};

/** Custom title-bar drag regions have no Tauri equivalent (Shell boundary rule 10). */
const appRegion = {
  selector: "Literal[value=/-webkit-app-region|WebkitAppRegion/]",
  message: "Use the native title bar; no drag regions (Shell boundary rule 10).",
};

export default tseslint.config(
  { ignores: ["**/dist/**", "**/node_modules/**", "core-client/src/generated/**", "test/fixtures/**"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["**/*.{ts,mts,tsx}"],
    languageOptions: { globals: { ...globals.node } },
  },
  {
    files: BROWSER_CODE,
    languageOptions: { globals: { ...globals.browser } },
    rules: {
      "no-restricted-imports": ["error", browserImports],
      "no-restricted-globals": ["error", ...nodeGlobals, ...storageGlobals],
      "no-restricted-properties": ["error", ...storageProperties],
      "no-restricted-syntax": ["error", appRegion],
    },
  },
  {
    files: ["ui/src/**/*.{ts,tsx}"],
    ignores: [SHELL_DIR],
    rules: {
      "no-restricted-imports": ["error", uiImports],
      "no-restricted-globals": ["error", ...nodeGlobals, ...storageGlobals, ...bridgeGlobals],
      "no-restricted-syntax": ["error", appRegion, ...bridgeAccess],
    },
  },
  {
    files: ["test/**/*.ts", "*/test/**/*.ts"],
    ignores: ["test/fetch-route.ts"],
    rules: { "no-restricted-syntax": ["error", routeFetch] },
  },
  {
    files: ["ui/src/**/*.tsx"],
    plugins: { "react-hooks": reactHooks },
    rules: reactHooks.configs.recommended.rules,
  },
) as Linter.Config[];
