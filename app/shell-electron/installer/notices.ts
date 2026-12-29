/**
 * Third-party notices of an installer (docs/plan.md §8, "Audience" and "License"): generated
 * for every build from what the build actually ships, never hand-maintained.
 *
 * - npm packages: every package `app/package-lock.json` marks as a runtime (non-dev) dependency of
 *   the app workspaces. That is a superset of what Vite and esbuild bundle into the UI and the main
 *   process, which is the safe side for notices.
 * - Electron and Chromium: Electron's own `LICENSE` and `LICENSES.chromium.html` ship in
 *   `resources/electron/`; this file points to them and adds the LGPL notice for the dynamically linked
 *   FFmpeg library and says where its source is (recorded exception, 2026-12-09).
 * - The core sidecar bundle carries its own inventory (`core/licenses/INVENTORY.md`); this file
 *   adds the LGPL notice for the FFmpeg library in OpenCV's wheel (`builtin`), says where its source
 *   is, and names the other components that are not under a permissive licence.
 */
import { existsSync, readFileSync, readdirSync } from "node:fs";
import path from "node:path";

interface LockPackage {
  version?: string;
  license?: string;
  dev?: boolean;
  link?: boolean;
}

export interface NpmNotice {
  name: string;
  version: string;
  license: string;
  /** Licence and notice file texts found in the package, in file-name order. */
  texts: string[];
}

const LICENSE_FILE = /^(licen[cs]e|copying|notice)/i;

/** Runtime npm packages of the app workspaces, from the lockfile, with their licence texts. */
export function npmNotices(appRoot: string): NpmNotice[] {
  const lock = JSON.parse(readFileSync(path.join(appRoot, "package-lock.json"), "utf8")) as {
    packages: Record<string, LockPackage>;
  };
  const notices: NpmNotice[] = [];
  for (const [key, entry] of Object.entries(lock.packages)) {
    if (!key.includes("node_modules/") || entry.dev || entry.link) continue;
    const name = key.slice(key.lastIndexOf("node_modules/") + "node_modules/".length);
    const dir = path.join(appRoot, key);
    const texts = existsSync(dir)
      ? readdirSync(dir)
          .filter((file) => LICENSE_FILE.test(file))
          .sort()
          .map((file) => readFileSync(path.join(dir, file), "utf8").trim())
      : [];
    notices.push({ name, version: entry.version ?? "?", license: entry.license ?? "UNKNOWN", texts });
  }
  return notices.sort((a, b) => a.name.localeCompare(b.name) || a.version.localeCompare(b.version));
}

/** Packages whose licence is missing or needs a decision before they may ship. */
export function unapprovedLicences(notices: NpmNotice[]): NpmNotice[] {
  // Permissive licences, plus MPL-2.0 (approved for Mediabunny) used unmodified.
  const allowed = /^(\(?(MIT|ISC|0BSD|BSD-2-Clause|BSD-3-Clause|Apache-2\.0|MPL-2\.0|BlueOak-1\.0\.0|CC0-1\.0|Python-2\.0|Unlicense)\)?( (OR|AND) )?)+$/;
  return notices.filter((n) => !allowed.test(n.license));
}

export function renderNotices(options: { productName: string; version: string; electronVersion: string; npm: NpmNotice[] }): string {
  const { productName, version, electronVersion, npm } = options;
  const lines = [
    `# Third-party notices — ${productName} ${version}`,
    "",
    `${productName} © 2026 wruwami. All rights reserved. The application includes the software listed`,
    "below, each under its own licence. This file is generated for every build.",
    "",
    "## Electron and Chromium",
    "",
    `This application is built on Electron ${electronVersion} (MIT, https://github.com/electron/electron).`,
    "Electron's licence is in `electron/LICENSE` and the licences of Chromium and its components",
    "are in `electron/LICENSES.chromium.html`, both in the application's resources folder (Windows:",
    "`resources` next to the executable; macOS: `Contents/Resources` inside the app).",
    "",
    "### FFmpeg (LGPL-2.1-or-later)",
    "",
    "Electron includes the FFmpeg library (`ffmpeg.dll` on Windows, `libffmpeg.dylib` on macOS), built",
    "from Chromium's FFmpeg sources with only LGPL components and linked dynamically. You may replace",
    "it with a compatible build of your own. The exact corresponding FFmpeg source of Electron",
    `${electronVersion} and its build configuration are published beside this release, on the same release`,
    "page as the installer.",
    "",
    "## Core sidecar (Python)",
    "",
    "The core runs on a bundled Python runtime. The Python Software Foundation licence and the",
    "licences of every Python package in the bundle are listed in `core/licenses/INVENTORY.md`",
    "(in the application's resources folder), with the licence texts next to it.",
    "",
    "### FFmpeg in OpenCV (LGPL-2.1-or-later)",
    "",
    "The built-in plugins use OpenCV (`opencv-python-headless`, Apache-2.0), whose Windows wheel",
    "includes an LGPL build of the FFmpeg library (`cv2/opencv_videoio_ffmpeg*.dll` in the core",
    "bundle), loaded dynamically by OpenCV and replaceable with a compatible build of your own. Its",
    "licence text is in `core/licenses/opencv-python-headless/LICENSE-3RD-PARTY.txt`. The exact",
    "corresponding FFmpeg source and its build configuration are published beside this release, on the",
    "same release page as the installer.",
    "",
    "### certifi (MPL-2.0)",
    "",
    "Mozilla's list of root certificates, used unmodified (https://github.com/certifi/python-certifi).",
    "Its licence text is in `core/licenses/certifi/`.",
    "",
    "### GCC runtime library in NumPy (GPL-3.0-or-later with the GCC Runtime Library Exception 3.1)",
    "",
    "The OpenBLAS library in the `numpy` wheel contains parts of the GCC runtime, which the exception",
    "allows in a program under any terms. The texts are in `core/licenses/numpy/`.",
    "",
    "### Microsoft runtime libraries",
    "",
    "The Python runtime and `numpy` include Microsoft Visual C++ runtime files, and Electron on Windows",
    "includes `d3dcompiler_47.dll`, unmodified and under Microsoft's terms for redistributable files.",
    "",
    "Model weights and GPL programs (ComfyUI, `ffmpeg` command-line builds) are never included;",
    "plugins download or use them from where you installed them.",
    "",
    "## npm packages",
    "",
    "| Package | Version | Licence |",
    "|---|---|---|",
    ...npm.map((n) => `| ${n.name} | ${n.version} | ${n.license} |`),
    "",
  ];
  for (const n of npm) {
    lines.push(`### ${n.name} ${n.version} (${n.license})`, "");
    if (n.texts.length === 0) lines.push("No licence file is included in the package; its licence is the one named above.", "");
    for (const text of n.texts) lines.push("```text", text, "```", "");
  }
  return lines.join("\n");
}
