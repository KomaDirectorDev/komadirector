// Bundles the render runtime into dist/: the Electron main process and preload (CommonJS; a
// sandboxed preload must be one file) and the page (browser script with Mediabunny and the shared
// timeline drawing), plus the page's HTML.
import { type BuildOptions, build } from "esbuild";
import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";

const root = path.resolve(import.meta.dirname, "..");
const dist = path.join(root, "dist");
const require = createRequire(import.meta.url);
const mediabunnyRoot = path.join(path.dirname(require.resolve("mediabunny")), "..", "..");
const mediabunny = JSON.parse(await readFile(path.join(mediabunnyRoot, "package.json"), "utf8")) as { version: string };

const node: BuildOptions = {
  bundle: true,
  platform: "node",
  format: "cjs",
  target: "node22",
  external: ["electron"],
  define: { MEDIABUNNY_VERSION: JSON.stringify(mediabunny.version) },
  sourcemap: true,
  logLevel: "info",
};

await mkdir(dist, { recursive: true });
await Promise.all([
  build({ ...node, entryPoints: [path.join(root, "src/main.ts")], outfile: path.join(dist, "main.cjs") }),
  build({ ...node, entryPoints: [path.join(root, "src/preload.ts")], outfile: path.join(dist, "preload.cjs") }),
  build({
    bundle: true,
    platform: "browser",
    format: "esm",
    target: "chrome130",
    sourcemap: true,
    logLevel: "info",
    define: { MEDIABUNNY_VERSION: JSON.stringify(mediabunny.version) },
    entryPoints: [path.join(root, "src/page.ts")],
    outfile: path.join(dist, "page.js"),
  }),
  // page.js bundles Mediabunny (MPL-2.0): its licence ships next to it (THIRD_PARTY_NOTICES.md).
  copyFile(path.join(mediabunnyRoot, "LICENSE"), path.join(dist, "mediabunny.LICENSE.txt")),
  writeFile(
    path.join(dist, "page.html"),
    '<!doctype html>\n<meta charset="utf-8">\n<title>render</title>\n<script type="module" src="page.js"></script>\n',
  ),
]);
