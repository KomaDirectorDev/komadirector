// Execute the real entry's first imports with no Electron process or filesystem access.
import assert from "node:assert/strict";
import path from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { buildSync } from "esbuild";
import { PRODUCT_NAME, UPDATE_TEST_APP } from "../../installer/config.ts";
import { settingsPath } from "../../src/theme.ts";

const startup = buildSync({
  entryPoints: [path.resolve(import.meta.dirname, "../../src/main.ts")],
  bundle: true,
  packages: "external",
  platform: "node",
  format: "cjs",
  write: false,
}).outputFiles[0]!.text;
const appData = path.resolve("test-roaming");
const stop = new Error("end of profile bootstrap");

interface Start {
  packaged: boolean;
  name: string;
  env?: NodeJS.ProcessEnv;
  switchValue?: string;
  /** What creating the profile folder throws. */
  mkdirError?: Error;
}

/** Run the entry's first imports: what they threw, and the profile calls made until then. */
function run({ packaged, name, env = {}, switchValue = "", mkdirError }: Start): { thrown: unknown; calls: string[][] } {
  const calls: string[][] = [];
  const app = {
    isPackaged: packaged,
    getName: () => name,
    getPath(key: string) {
      assert.equal(key, "appData", "no userData access before the profile is set");
      return appData;
    },
    setPath(key: string, folder: string) { calls.push([key, folder]); },
    commandLine: { getSwitchValue: (key: string) => key === "user-data-dir" ? switchValue : "" },
  };
  // Only the directory creation and two setPath calls are available before the shell loads.
  function load(id: string) {
    if (id === "electron") return { app };
    if (id === "node:path") return path;
    if (id === "node:fs") return { mkdirSync: (folder: string) => {
      if (mkdirError) throw mkdirError;
      calls.push(["mkdir", folder]);
    } };
    if (id === "@komadirector/core-client") throw stop;
    throw new Error("unexpected early dependency " + id);
  }
  try {
    runInNewContext(startup, { require: load, process: { env } });
  } catch (thrown) {
    return { thrown, calls };
  }
  throw new Error("the entry went past the profile bootstrap");
}

function boot(packaged: boolean, name: string, env: NodeJS.ProcessEnv = {}, switchValue = ""): string {
  const { thrown, calls } = run({ packaged, name, env, switchValue });
  assert.equal(thrown, stop);
  const profile = calls[0]?.[1];
  assert.ok(profile);
  assert.deepEqual(calls, [["mkdir", profile], ["userData", profile], ["sessionData", profile]]);
  return profile;
}

test("the shell sets both paths before loading any profile consumer, even on a first launch", () => {
  const production = boot(true, PRODUCT_NAME);
  const development = boot(false, "@komadirector/shell-electron");
  const update = boot(true, UPDATE_TEST_APP.productName);
  const settings = path.dirname(settingsPath({ APPDATA: appData }, "win32"));
  assert.equal(settings, path.join(appData, "komadirector"));
  assert.equal(production, path.join(appData, "KomaDirector Desktop"));
  assert.equal(development, path.join(appData, "@komadirector", "shell-electron"));
  assert.equal(update, path.join(appData, UPDATE_TEST_APP.productName));
  assert.equal(new Set([settings, production, development, update].map((p) => p.toLowerCase())).size, 4);
});

test("smoke and update tests keep temporary profiles and only unpackaged tests use the environment override", () => {
  const temp = path.resolve("smoke-profile");
  const dev = path.resolve("dev-profile");
  const env = { KOMADIRECTOR_TEST: "1", KOMADIRECTOR_USER_DATA_DIR: dev };
  assert.equal(boot(true, PRODUCT_NAME, env, temp), temp);
  assert.equal(boot(true, UPDATE_TEST_APP.productName, env, temp), temp);
  assert.equal(boot(false, "dev", env), dev);
  assert.equal(boot(true, PRODUCT_NAME, env), path.join(appData, "KomaDirector Desktop"));
  assert.equal(boot(false, "dev", { KOMADIRECTOR_USER_DATA_DIR: dev }), path.join(appData, "@komadirector", "shell-electron"));
});

test("a relative test profile stops the start before any path is set", () => {
  const env = { KOMADIRECTOR_TEST: "1", KOMADIRECTOR_USER_DATA_DIR: "relative-profile" };
  const { thrown, calls } = run({ packaged: false, name: "dev", env });
  assert.match(String(thrown), /The test profile must be an absolute path/);
  assert.deepEqual(calls, []);
});

test("the command line's profile is ignored outside tests", () => {
  const given = path.resolve("smoke-profile");
  assert.equal(boot(true, PRODUCT_NAME, {}, given), path.join(appData, "KomaDirector Desktop"));
});

test("a profile folder that cannot be created is never set as the profile", () => {
  const mkdirError = new Error("no access");
  const { thrown, calls } = run({ packaged: true, name: PRODUCT_NAME, mkdirError });
  assert.equal(thrown, mkdirError);
  assert.deepEqual(calls, []);
});
