/**
 * electron-builder configuration of the installers, as a pure function of the environment so
 * the signing decisions are unit-tested (test/unit/installer-config.test.ts).
 *
 * Signing and notarisation are driven only by environment variables (docs/release.md). When they
 * are absent the build is unsigned and still succeeds: Windows skips signtool, macOS signs ad hoc
 * (an arm64 app needs at least an ad-hoc signature to start) and skips notarisation. Secrets are
 * never read into the configuration: electron-builder reads them from the environment itself.
 *
 * The render.webcodecs runtime ships unpacked next to the asar (app.asar.unpacked), and the
 * app's own executable runs it (src/render-runtime.ts).
 *
 * The core sidecar bundle ships as `resources/core` (extraResources), outside the asar:
 * - macOS: every Mach-O file in it (`bin/python3*`, `*.dylib`, `*.so`) is signed with the hardened
 *   runtime and `entitlements.mac.plist`, so notarisation accepts the nested binaries; its other
 *   files (`.py`, `.pyc`, wheels, …) are skipped by `signIgnore` (they are sealed by the app's
 *   signature as resources instead of each carrying its own).
 * - Windows: `python*.exe`, `*.dll` and `*.pyd` are signed with the same certificate as the app.
 */
import type { Configuration } from "electron-builder";
import path from "node:path";
import { UPDATE_TEST_PRODUCT } from "../src/profile-names.ts";
import { isLoopbackFeedUrl } from "../src/update-feed.ts";

export type Env = Readonly<Record<string, string | undefined>>;

export const APP_ID = "io.github.komadirectordev.komadirector";
/** Display name used for the executable, application bundle and installer shortcuts. */
export const PRODUCT_NAME = "KomaDirector";
/** The local update test (scripts/update-local-test.mts) builds a separate product, so its install,
 * registry entries, profile and update cache never meet a real KomaDirector on the test machine. */
export const UPDATE_TEST_APP = {
  appId: "io.github.komadirectordev.komadirector.updatetest",
  name: "komadirector-update-test",
  productName: UPDATE_TEST_PRODUCT,
} as const;
export const UPDATE_RELEASES = { provider: "github", owner: "KomaDirectorDev", repo: "komadirector-releases" } as const;

/** Everything under the bundle except its interpreter folder and native libraries. */
export const MAC_SIGN_IGNORE = String.raw`/Contents/Resources/core/(?!bin/)(?!.*\.(?:so|dylib)$).+`;

export interface SigningPlan {
  /** How the Windows build is signed: `certificate` (a .pfx through CSC_LINK / WIN_CSC_LINK),
   * `azure` (Azure Trusted Signing) or `none`. */
  windows: "certificate" | "azure" | "none";
  /** How the macOS build is signed: `developer-id` (CSC_LINK or CSC_NAME) or `ad-hoc`. */
  mac: "developer-id" | "ad-hoc";
  /** Which notarisation credentials are present, or `none` (notarisation skipped). */
  notarize: "api-key" | "apple-id" | "keychain-profile" | "none";
}

const has = (env: Env, ...names: string[]): boolean => names.every((name) => (env[name] ?? "").trim() !== "");

/** What will be signed and notarised with the given environment (names only, never values). */
export function signingPlan(env: Env): SigningPlan {
  const windows = has(env, "WIN_CSC_LINK") || has(env, "CSC_LINK")
    ? "certificate"
    : has(env, "AZURE_SIGN_ENDPOINT", "AZURE_SIGN_ACCOUNT", "AZURE_SIGN_PROFILE", "AZURE_SIGN_PUBLISHER")
      ? "azure"
      : "none";
  const mac = has(env, "CSC_LINK") || has(env, "CSC_NAME") ? "developer-id" : "ad-hoc";
  let notarize: SigningPlan["notarize"] = "none";
  if (mac === "developer-id") {
    if (has(env, "APPLE_API_KEY", "APPLE_API_KEY_ID", "APPLE_API_ISSUER")) notarize = "api-key";
    else if (has(env, "APPLE_ID", "APPLE_APP_SPECIFIC_PASSWORD", "APPLE_TEAM_ID")) notarize = "apple-id";
    else if (has(env, "APPLE_KEYCHAIN", "APPLE_KEYCHAIN_PROFILE")) notarize = "keychain-profile";
  }
  return { windows, mac, notarize };
}

export interface InstallerInputs {
  /** The built core bundle, shipped as resources/core. */
  coreBundle: string;
  /** Generated third-party notices, shipped as resources/THIRD_PARTY_NOTICES.md. */
  noticesFile: string;
  /** Electron's distribution folder (node_modules/electron/dist): its LICENSE and
   * LICENSES.chromium.html ship as resources/electron/ on both systems. */
  electronDist: string;
  /** The repository's LICENSE, shipped as resources/LICENSE. */
  licenseFile: string;
  /** This file's folder: entitlements and other build resources. */
  resourcesDir: string;
  /** Where installers are written. */
  outDir: string;
  electronVersion: string;
  version: string;
  release?: boolean;
  /** Local update test only: the loopback feed of a throwaway, unsigned test product. */
  updateTestFeed?: string;
}

export function assertReleaseSigning(platform: "win32" | "darwin", version: string, plan: SigningPlan): void {
  if (!/^\d+\.\d+\.\d+$/.test(version)) throw new Error("Update releases require a stable version (major.minor.patch).");
  if (platform === "win32" && plan.windows === "none") throw new Error("Update releases require Windows code signing.");
  if (platform === "darwin" && (plan.mac !== "developer-id" || plan.notarize === "none")) {
    throw new Error("Update releases require macOS Developer ID signing and notarisation.");
  }
}

export function installerConfig(inputs: InstallerInputs, env: Env): Configuration {
  const plan = signingPlan(env);
  const testFeed = inputs.updateTestFeed;
  if (testFeed !== undefined) {
    if (inputs.release) throw new Error("A release build never uses the local update test feed.");
    if (!isLoopbackFeedUrl(testFeed)) throw new Error("The local update test feed must be on 127.0.0.1, [::1] or localhost.");
  }
  const entitlements = path.join(inputs.resourcesDir, "entitlements.mac.plist");
  const artifactPrefix = inputs.release ? "komadirector" : "${productName}";
  const forceCodeSigning = inputs.release || env.KOMADIRECTOR_REQUIRE_SIGNING === "1";
  return {
    appId: testFeed ? UPDATE_TEST_APP.appId : APP_ID,
    productName: testFeed ? UPDATE_TEST_APP.productName : PRODUCT_NAME,
    copyright: "Copyright (c) 2026 wruwami. All rights reserved.",
    electronVersion: inputs.electronVersion,
    // The Electron the tests ran, from node_modules (no second download).
    electronDist: inputs.electronDist,
    extraMetadata: {
      version: inputs.version,
      ...(testFeed ? { name: UPDATE_TEST_APP.name, productName: UPDATE_TEST_APP.productName } : {}),
    },
    // The staged app (package.json, shell-electron/dist, ui/dist) is the build's project folder.
    directories: { output: inputs.outDir, buildResources: inputs.resourcesDir },
    files: ["**/*", "!**/*.map"],
    // The staged app has no node_modules: main and preload are bundled by esbuild, the UI by Vite.
    npmRebuild: false,
    nodeGypRebuild: false,
    asar: true,
    // The render.webcodecs runtime: the app's own executable runs it, and the Python core
    // checks that its entry exists, so it ships as real files (src/render-runtime.ts).
    asarUnpack: ["render-webcodecs/**"],
    extraResources: [
      { from: inputs.coreBundle, to: "core", filter: ["**/*"] },
      { from: inputs.noticesFile, to: "THIRD_PARTY_NOTICES.md" },
      { from: inputs.licenseFile, to: "LICENSE" },
      { from: inputs.electronDist, to: "electron", filter: ["LICENSE", "LICENSES.chromium.html"] },
    ],
    // Hardening (https://www.electronjs.org/docs/latest/tutorial/fuses): the app never runs as
    // plain Node, takes no NODE_OPTIONS or --inspect, and loads only its own, checked app.asar.
    electronFuses: {
      runAsNode: false,
      enableCookieEncryption: true,
      enableNodeOptionsEnvironmentVariable: false,
      enableNodeCliInspectArguments: false,
      enableEmbeddedAsarIntegrityValidation: true,
      onlyLoadAppFromAsar: true,
    },
    win: {
      target: [{ target: "nsis", arch: ["x64"] }],
      // The core bundle's interpreter, DLLs and extension modules are signed like the app.
      signExts: [".dll", ".pyd"],
      ...(plan.windows === "azure"
        ? {
            azureSignOptions: {
              publisherName: env.AZURE_SIGN_PUBLISHER ?? "",
              endpoint: env.AZURE_SIGN_ENDPOINT ?? "",
              codeSigningAccountName: env.AZURE_SIGN_ACCOUNT ?? "",
              certificateProfileName: env.AZURE_SIGN_PROFILE ?? "",
            },
          }
        : {}),
      // A release build fails instead of silently producing an unsigned installer.
      forceCodeSigning,
    },
    nsis: {
      // Per-user install by default (no administrator rights); the user may choose all users.
      oneClick: false,
      perMachine: false,
      allowElevation: true,
      allowToChangeInstallationDirectory: true,
      artifactName: artifactPrefix + "-${version}-win-${arch}-setup.${ext}",
      // User data (projects, settings, plugin environments) is never removed by the uninstaller.
      deleteAppDataOnUninstall: false,
      // The local update test leaves no shortcut on the test machine's desktop or Start menu.
      ...(testFeed ? { createDesktopShortcut: false, createStartMenuShortcut: false } : {}),
    },
    mac: {
      target: [
        { target: "dmg", arch: ["arm64"] },
        { target: "zip", arch: ["arm64"] },
      ],
      category: "public.app-category.video",
      ...(inputs.release ? { artifactName: artifactPrefix + "-${version}-mac-${arch}.${ext}" } : {}),
      // With a certificate electron-builder imports CSC_LINK (or finds CSC_NAME in the keychain);
      // without one, "-" signs ad hoc instead of searching the keychain for any identity.
      ...(plan.mac === "developer-id" ? {} : { identity: "-" }),
      hardenedRuntime: true,
      entitlements,
      // Nested binaries (the core's Python, its libraries) get the same entitlements: they run as
      // their own processes, not as children inheriting a sandbox.
      entitlementsInherit: entitlements,
      signIgnore: [MAC_SIGN_IGNORE],
      notarize: plan.notarize !== "none",
      forceCodeSigning,
    },
    dmg: { artifactName: artifactPrefix + "-${version}-mac-${arch}.${ext}" },
    publish: inputs.release
      ? { ...UPDATE_RELEASES, channel: "latest", private: false }
      : testFeed
        ? { provider: "generic", url: testFeed, channel: "latest" }
        : null,
  };
}
