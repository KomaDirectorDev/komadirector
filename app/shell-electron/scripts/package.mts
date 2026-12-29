// Builds the installers: Windows NSIS (x64) on Windows, macOS DMG and ZIP (arm64) on a Mac.
//
//   npm run package -w @komadirector/shell-electron            # installer for this system
//   npm run package -w @komadirector/shell-electron -- --dir   # unpacked app only (smoke tests)
//   npm run package -w @komadirector/shell-electron -- --release # signed installers and update feed
//   npm run package -w @komadirector/shell-electron -- --update-test-feed=http://127.0.0.1:<port> --version=<x.y.z>
//       # local update test only (scripts/update-local-test.mts): a separate, unsigned test product
//       # that updates from that loopback feed in test mode; never a release
//
// Steps: build the UI, the shell and the render.webcodecs runtime, stage them in build/installer/app (the repository layout, so
// main.ts finds ui/dist the same way as in a checkout), generate the third-party notices, then run
// electron-builder with installer/config.ts. The core sidecar bundle must be built first:
// KOMADIRECTOR_CORE_BUNDLE names it, default build/core-bundle/komadirector-core at the repository root.
//
// Signing and notarisation follow the environment (docs/release.md); without credentials the
// build is unsigned (macOS: ad hoc) and says so. Output: build/installer/out.
import { build as electronBuilder } from "electron-builder";
import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { PRODUCT_NAME, assertReleaseSigning, installerConfig, signingPlan } from "../installer/config.ts";
import { npmNotices, renderNotices, unapprovedLicences } from "../installer/notices.ts";
import { isLocalTestFeed } from "../src/update-feed.ts";

const shellDir = path.resolve(import.meta.dirname, "..");
const appRoot = path.resolve(shellDir, "..");
const repoRoot = path.resolve(appRoot, "..");
const workDir = path.join(repoRoot, "build", "installer");
const stageDir = path.join(workDir, "app");
const outDir = path.join(workDir, "out");
const dirOnly = process.argv.includes("--dir");
const release = process.argv.includes("--release");
const platform = process.platform;
if (platform !== "win32" && platform !== "darwin") throw new Error(`installers are built on Windows or macOS, not ${platform}`);
if (release && dirOnly) throw new Error("Build installers to generate update release files.");
const option = (name: string): string | undefined =>
  process.argv.find((arg) => arg.startsWith(`--${name}=`))?.slice(name.length + 3);
const updateTestFeed = option("update-test-feed");
const versionOverride = option("version");
if (updateTestFeed !== undefined && (release || dirOnly)) throw new Error("--update-test-feed builds a test installer only.");
if (versionOverride !== undefined && updateTestFeed === undefined) {
  throw new Error("--version is for the local update test only; other builds take package.json's version.");
}
if (versionOverride !== undefined && !/^\d+\.\d+\.\d+$/.test(versionOverride)) throw new Error("--version must be major.minor.patch.");

const coreBundle = path.resolve(process.env.KOMADIRECTOR_CORE_BUNDLE ?? path.join(repoRoot, "build", "core-bundle", "komadirector-core"));
const corePython = platform === "win32" ? path.join(coreBundle, "python.exe") : path.join(coreBundle, "bin", "python3");
if (!existsSync(corePython)) {
  throw new Error(
    `no core bundle at ${coreBundle} (missing ${path.relative(coreBundle, corePython)}). Build it first ` +
      "(see core/packaging/) or point KOMADIRECTOR_CORE_BUNDLE at a built bundle for this system.",
  );
}

const readJson = (file: string): { version: string } => JSON.parse(readFileSync(file, "utf8")) as { version: string };
const version = versionOverride ?? readJson(path.join(shellDir, "package.json")).version;
const electronVersion = readJson(path.join(appRoot, "node_modules", "electron", "package.json")).version;
const plan = signingPlan(process.env);
if (release) assertReleaseSigning(platform, version, plan);

// 1. Build the UI and the shell (never ship a stale dist).
// npm's own CLI through this Node (npm sets npm_execpath), so npm.cmd needs no shell.
const npmCli = process.env.npm_execpath;
if (!npmCli) throw new Error("run this through npm: npm run package -w @komadirector/shell-electron");
for (const workspace of ["@komadirector/ui", "@komadirector/shell-electron", "@komadirector/render-webcodecs"]) {
  execFileSync(process.execPath, [npmCli, "run", "build", "-w", workspace], { cwd: appRoot, stdio: "inherit" });
}

// 2. Stage the app: package.json, shell-electron/dist (entry, main, preload), ui/dist, and the
//    render.webcodecs runtime (render-webcodecs/dist, unpacked from the asar by installer/config.ts).
rmSync(workDir, { recursive: true, force: true });
mkdirSync(stageDir, { recursive: true });
cpSync(path.join(shellDir, "dist"), path.join(stageDir, "shell-electron", "dist"), { recursive: true });
cpSync(path.join(appRoot, "ui", "dist"), path.join(stageDir, "ui", "dist"), { recursive: true });
cpSync(path.join(appRoot, "render-webcodecs", "dist"), path.join(stageDir, "render-webcodecs", "dist"), { recursive: true });
writeFileSync(
  path.join(stageDir, "package.json"),
  `${JSON.stringify(
    {
      name: "komadirector",
      productName: PRODUCT_NAME,
      version,
      description: "Lay out cuts, fill the gaps between them with AI, and assemble a video",
      author: "wruwami",
      license: "UNLICENSED",
      // The shell, or the render.webcodecs runtime when the core's render plugin starts the app.
      main: "shell-electron/dist/entry.cjs",
    },
    null,
    2,
  )}\n`,
);

// 3. Third-party notices.
const npmPackages = npmNotices(appRoot);
const unapproved = unapprovedLicences(npmPackages);
if (unapproved.length > 0) {
  throw new Error(
    `licences that need a decision before shipping (docs/plan.md §8): ${unapproved.map((n) => `${n.name}@${n.version} (${n.license})`).join(", ")}`,
  );
}
const noticesFile = path.join(workDir, "THIRD_PARTY_NOTICES.md");
writeFileSync(noticesFile, renderNotices({ productName: PRODUCT_NAME, version, electronVersion, npm: npmPackages }));

// 4. electron-builder.
console.log(
  platform === "win32"
    ? `signing: windows=${plan.windows}${plan.windows === "none" ? " (unsigned build)" : ""}`
    : `signing: mac=${plan.mac}, notarize=${plan.notarize}${plan.notarize === "none" ? " (not notarised)" : ""}`,
);
const config = installerConfig(
  {
    coreBundle,
    noticesFile,
    electronDist: path.join(appRoot, "node_modules", "electron", "dist"),
    licenseFile: path.join(repoRoot, "LICENSE"),
    resourcesDir: path.join(shellDir, "installer"),
    outDir,
    electronVersion,
    version,
    release,
    ...(updateTestFeed !== undefined ? { updateTestFeed } : {}),
  },
  process.env,
);
if (updateTestFeed !== undefined) console.log(`local update test build ${version}: feed ${updateTestFeed} (never a release)`);
const artifacts = await electronBuilder({
  projectDir: stageDir,
  config,
  publish: "never", // Build both platform feeds first, then upload them to one draft release.
  ...(platform === "win32" ? { win: [dirOnly ? "dir" : "nsis"] } : { mac: dirOnly ? ["dir"] : ["dmg", "zip"] }),
});
if (release) {
  const manifest = platform === "win32" ? "latest.yml" : "latest-mac.yml";
  if (!existsSync(path.join(outDir, manifest))) throw new Error(`Update build did not produce ${manifest}.`);
  if (platform === "win32") {
    const clientConfig = readFileSync(path.join(outDir, "win-unpacked", "resources", "app-update.yml"), "utf8");
    if (!/^publisherName:\s+\S/m.test(clientConfig)) {
      throw new Error("Windows update configuration must name the signing publisher.");
    }
  }
}
if (updateTestFeed !== undefined && platform === "win32") {
  const clientConfig = readFileSync(path.join(outDir, "win-unpacked", "resources", "app-update.yml"), "utf8");
  if (!isLocalTestFeed(clientConfig)) throw new Error("The local update test build must embed its loopback feed.");
  if (!existsSync(path.join(outDir, "latest.yml"))) throw new Error("The local update test build did not produce latest.yml.");
}
for (const artifact of artifacts) console.log(`built ${path.relative(repoRoot, artifact)}`);
if (dirOnly) console.log(`built the unpacked app in ${path.relative(repoRoot, config.directories?.output ?? "")}`);
