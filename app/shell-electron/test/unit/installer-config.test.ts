// Installer configuration: signing follows the environment and is skipped cleanly without it,
// the core bundle ships as resources/core, and macOS signs only its Mach-O files.
import assert from "node:assert/strict";
import path from "node:path";
import { describe, it } from "node:test";
import {
  APP_ID,
  MAC_SIGN_IGNORE,
  PRODUCT_NAME,
  UPDATE_TEST_APP,
  assertReleaseSigning,
  installerConfig,
  signingPlan,
} from "../../installer/config.ts";
import { isLocalTestFeed, isLoopbackFeedUrl } from "../../src/update-feed.ts";
import { type NpmNotice, npmNotices, renderNotices, unapprovedLicences } from "../../installer/notices.ts";

const inputs = {
  coreBundle: "/bundle/komadirector-core",
  noticesFile: "/stage/THIRD_PARTY_NOTICES.md",
  electronDist: "/electron/dist",
  licenseFile: "/repo/LICENSE",
  resourcesDir: "/repo/app/shell-electron/installer",
  outDir: "/stage/out",
  electronVersion: "45.6.1",
  version: "0.1.0",
};

describe("signingPlan", () => {
  it("signs nothing and notarises nothing without credentials", () => {
    assert.deepEqual(signingPlan({}), { windows: "none", mac: "ad-hoc", notarize: "none" });
  });

  it("treats empty variables as absent (unset repository secrets expand to empty strings)", () => {
    assert.deepEqual(signingPlan({ CSC_LINK: "", WIN_CSC_LINK: " ", APPLE_API_KEY: "" }), {
      windows: "none",
      mac: "ad-hoc",
      notarize: "none",
    });
  });

  it("uses a certificate when CSC_LINK or WIN_CSC_LINK is set", () => {
    assert.equal(signingPlan({ WIN_CSC_LINK: "x" }).windows, "certificate");
    assert.equal(signingPlan({ CSC_LINK: "x" }).windows, "certificate");
    assert.equal(signingPlan({ CSC_LINK: "x" }).mac, "developer-id");
    assert.equal(signingPlan({ CSC_NAME: "Developer ID Application: X" }).mac, "developer-id");
  });

  it("uses Azure Trusted Signing only when all its settings are present", () => {
    const azure = { AZURE_SIGN_ENDPOINT: "e", AZURE_SIGN_ACCOUNT: "a", AZURE_SIGN_PROFILE: "p", AZURE_SIGN_PUBLISHER: "n" };
    assert.equal(signingPlan(azure).windows, "azure");
    assert.equal(signingPlan({ ...azure, AZURE_SIGN_PROFILE: "" }).windows, "none");
  });

  it("notarises only a Developer ID build with a complete credential set", () => {
    const key = { APPLE_API_KEY: "k", APPLE_API_KEY_ID: "i", APPLE_API_ISSUER: "s" };
    assert.equal(signingPlan(key).notarize, "none", "ad-hoc builds cannot be notarised");
    assert.equal(signingPlan({ CSC_LINK: "c", ...key }).notarize, "api-key");
    assert.equal(signingPlan({ CSC_LINK: "c", APPLE_ID: "a", APPLE_APP_SPECIFIC_PASSWORD: "p", APPLE_TEAM_ID: "t" }).notarize, "apple-id");
    assert.equal(signingPlan({ CSC_LINK: "c", APPLE_KEYCHAIN: "k", APPLE_KEYCHAIN_PROFILE: "p" }).notarize, "keychain-profile");
    assert.equal(signingPlan({ CSC_LINK: "c", APPLE_ID: "a", APPLE_TEAM_ID: "t" }).notarize, "none");
  });
});

describe("installerConfig", () => {
  it("generates a public stable update feed only for explicitly requested release builds", () => {
    assert.equal(installerConfig(inputs, {}).publish, null);
    const config = installerConfig({ ...inputs, release: true }, { GH_TOKEN: "NOT-FOR-THE-APP" });
    assert.deepEqual(config.publish, {
      provider: "github", owner: "KomaDirectorDev", repo: "komadirector-releases", channel: "latest", private: false,
    });
    assert.equal(config.win?.forceCodeSigning, true);
    assert.equal(config.mac?.forceCodeSigning, true);
    assert.equal(config.mac?.artifactName, "komadirector-${version}-mac-${arch}.${ext}");
    assert.doesNotMatch(JSON.stringify(config), /NOT-FOR-THE-APP/);
  });

  it("builds the local update test as a separate, unsigned product with a loopback feed only", () => {
    const config = installerConfig({ ...inputs, updateTestFeed: "http://127.0.0.1:8123" }, { KOMADIRECTOR_REQUIRE_SIGNING: "" });
    assert.deepEqual(config.publish, { provider: "generic", url: "http://127.0.0.1:8123", channel: "latest" });
    assert.equal(config.appId, UPDATE_TEST_APP.appId);
    assert.notEqual(config.appId, APP_ID);
    assert.equal(config.productName, UPDATE_TEST_APP.productName);
    assert.deepEqual(config.extraMetadata, { version: "0.1.0", name: UPDATE_TEST_APP.name, productName: UPDATE_TEST_APP.productName });
    assert.equal(config.nsis?.createDesktopShortcut, false);
    assert.equal(config.nsis?.createStartMenuShortcut, false);
    assert.throws(() => installerConfig({ ...inputs, updateTestFeed: "https://example.com/feed" }, {}), /127\.0\.0\.1/);
    assert.throws(() => installerConfig({ ...inputs, release: true, updateTestFeed: "http://127.0.0.1:8123" }, {}), /never uses/);
    // Builds without the test feed keep the real product identity.
    assert.equal(PRODUCT_NAME, "KomaDirector");
    assert.equal(installerConfig(inputs, {}).nsis?.deleteAppDataOnUninstall, false);
    assert.equal(installerConfig(inputs, {}).appId, APP_ID);
    assert.equal(installerConfig({ ...inputs, release: true }, {}).productName, PRODUCT_NAME);
  });

  it("tells a loopback test feed from the release feed (update-feed.ts)", () => {
    assert.equal(isLocalTestFeed("provider: generic\nurl: http://127.0.0.1:8123\nupdaterCacheDirName: x\n"), true);
    assert.equal(isLocalTestFeed("provider: generic\r\nurl: 'http://localhost:9000/feed'\r\n"), true);
    assert.equal(isLocalTestFeed("owner: KomaDirectorDev\nrepo: komadirector-releases\nprovider: github\npublisherName:\n  - X\n"), false);
    assert.equal(isLocalTestFeed("provider: generic\nurl: https://updates.example.com\n"), false);
    assert.equal(isLocalTestFeed("provider: generic\nurl: http://127.0.0.1.example.com\n"), false);
    assert.equal(isLocalTestFeed("provider: github\nurl: http://127.0.0.1:1\n"), false);
    assert.equal(isLoopbackFeedUrl("file:///C:/feed"), false);
    assert.equal(isLoopbackFeedUrl("not a url"), false);
  });

  it("requires signing and a stable version before building release assets", () => {
    assert.throws(() => assertReleaseSigning("win32", "0.2.0", signingPlan({})), /Windows code signing/);
    assert.throws(() => assertReleaseSigning("darwin", "0.2.0", signingPlan({ CSC_LINK: "c" })), /notarisation/);
    const signed = signingPlan({ CSC_LINK: "c", APPLE_KEYCHAIN: "k", APPLE_KEYCHAIN_PROFILE: "p" });
    assert.doesNotThrow(() => assertReleaseSigning("darwin", "0.2.0", signed));
    assert.doesNotThrow(() => assertReleaseSigning("win32", "0.2.0", signed));
    assert.throws(() => assertReleaseSigning("win32", "0.2.0-beta.1", signed), /stable version/);
  });

  it("unsigned: ad-hoc macOS signature, no notarisation, signing not forced", () => {
    const config = installerConfig(inputs, {});
    assert.equal(config.mac?.identity, "-");
    assert.equal(config.mac?.notarize, false);
    assert.equal(config.mac?.forceCodeSigning, false);
    assert.equal(config.win?.forceCodeSigning, false);
    assert.equal(config.win?.azureSignOptions, undefined);
  });

  it("signed: Developer ID from the environment, hardened runtime, notarised", () => {
    const config = installerConfig(inputs, { CSC_LINK: "c", APPLE_API_KEY: "k", APPLE_API_KEY_ID: "i", APPLE_API_ISSUER: "s" });
    assert.ok(!("identity" in (config.mac ?? {})), "electron-builder picks the identity from CSC_LINK");
    assert.equal(config.mac?.hardenedRuntime, true);
    assert.equal(config.mac?.notarize, true);
    const entitlements = path.join(inputs.resourcesDir, "entitlements.mac.plist");
    assert.equal(config.mac?.entitlements, entitlements);
    assert.equal(config.mac?.entitlementsInherit, entitlements, "nested binaries get the same entitlements");
  });

  it("puts no secret values into the configuration", () => {
    const secrets = { CSC_LINK: "SECRET-1", CSC_KEY_PASSWORD: "SECRET-2", APPLE_API_KEY: "SECRET-3", APPLE_API_KEY_ID: "i", APPLE_API_ISSUER: "s" };
    assert.doesNotMatch(JSON.stringify(installerConfig(inputs, secrets)), /SECRET-/);
  });

  it("KOMADIRECTOR_REQUIRE_SIGNING=1 makes an unsigned release build fail", () => {
    const config = installerConfig(inputs, { KOMADIRECTOR_REQUIRE_SIGNING: "1" });
    assert.equal(config.win?.forceCodeSigning, true);
    assert.equal(config.mac?.forceCodeSigning, true);
  });

  it("passes Azure Trusted Signing settings through", () => {
    const config = installerConfig(inputs, { AZURE_SIGN_ENDPOINT: "https://e", AZURE_SIGN_ACCOUNT: "a", AZURE_SIGN_PROFILE: "p", AZURE_SIGN_PUBLISHER: "n" });
    assert.deepEqual(config.win?.azureSignOptions, { publisherName: "n", endpoint: "https://e", codeSigningAccountName: "a", certificateProfileName: "p" });
  });

  it("ships the core bundle as resources/core and signs its Windows binaries", () => {
    const config = installerConfig(inputs, {});
    const resources = config.extraResources as { from: string; to: string }[];
    assert.ok(resources.some((r) => r.from === inputs.coreBundle && r.to === "core"));
    assert.ok(resources.some((r) => r.to === "THIRD_PARTY_NOTICES.md"));
    assert.ok(resources.some((r) => r.to === "electron"));
    assert.deepEqual(config.win?.signExts, [".dll", ".pyd"]);
  });

  it("ships the render.webcodecs runtime unpacked, where the core can find it", () => {
    assert.deepEqual(installerConfig(inputs, {}).asarUnpack, ["render-webcodecs/**"]);
  });
});

describe("MAC_SIGN_IGNORE", () => {
  const ignore = new RegExp(MAC_SIGN_IGNORE);
  const app = "/out/mac-arm64/KomaDirector.app/Contents";
  it("signs the core's interpreter and native libraries", () => {
    for (const file of ["Resources/core/bin/python3.12", "Resources/core/lib/libpython3.12.dylib", "Resources/core/lib/python3.12/lib-dynload/_ssl.cpython-312-darwin.so"]) {
      assert.doesNotMatch(`${app}/${file}`, ignore, file);
    }
  });
  it("skips the core's other files and never touches Electron's own binaries", () => {
    for (const file of ["Resources/core/lib/python3.12/os.pyc", "Resources/core/lib/python3.12/ensurepip/_bundled/pip.whl", "Resources/core/licenses/INVENTORY.md"]) {
      assert.match(`${app}/${file}`, ignore, file);
    }
    for (const file of ["MacOS/KomaDirector", "Frameworks/Electron Framework.framework/Electron Framework", "Resources/app.asar"]) {
      assert.doesNotMatch(`${app}/${file}`, ignore, file);
    }
  });
});

describe("notices", () => {
  const appRoot = path.resolve(import.meta.dirname, "..", "..", "..");
  it("lists the app's runtime npm packages with licence texts and no dev tools", () => {
    const notices = npmNotices(appRoot);
    const names = notices.map((n) => n.name);
    assert.ok(names.includes("react"));
    assert.ok(!names.includes("electron"), "dev dependency");
    assert.ok(!names.includes("typescript"), "dev dependency");
    assert.ok(!names.some((n) => n.startsWith("@komadirector/")), "own workspaces are not third party");
    assert.ok(notices.find((n) => n.name === "react")?.texts[0]?.includes("MIT"));
    assert.deepEqual(unapprovedLicences(notices), [], "every shipped licence is approved");
  });

  it("flags copyleft and unknown licences", () => {
    const n = (license: string): NpmNotice => ({ name: "x", version: "1", license, texts: [] });
    assert.deepEqual(unapprovedLicences([n("MIT"), n("(MIT OR Apache-2.0)"), n("MPL-2.0")]), []);
    assert.equal(unapprovedLicences([n("GPL-3.0"), n("UNKNOWN"), n("LGPL-2.1")]).length, 3);
  });

  it("renders the FFmpeg LGPL notice and points to the core's inventory", () => {
    const text = renderNotices({ productName: "KomaDirector", version: "0.1.0", electronVersion: "45.6.1", npm: [] });
    assert.match(text, /2026 wruwami\. All rights reserved/);
    assert.doesNotMatch(text, /KomaDirector is licensed under the MIT License/);
    assert.match(text, /FFmpeg \(LGPL-2\.1-or-later\)/);
    assert.match(text, /core\/licenses\/INVENTORY\.md/);
    assert.match(text, /FFmpeg in OpenCV \(LGPL-2\.1-or-later\)/);
    assert.match(text, /core\/licenses\/opencv-python-headless\/LICENSE-3RD-PARTY\.txt/);
    assert.equal(text.match(/published beside this release/g)?.length, 2, "where the source of both FFmpeg builds is");
    assert.doesNotMatch(text, /on request/i);
    assert.match(text, /certifi \(MPL-2\.0\)/);
    assert.match(text, /core\/licenses\/certifi\//);
  });
});
