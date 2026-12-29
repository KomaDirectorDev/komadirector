// Bundles the Electron main process and preload into dist/ with esbuild.
// The preload must be one CommonJS file: a sandboxed preload cannot load other modules.
import { type BuildOptions, build } from "esbuild";
import path from "node:path";

const root = path.resolve(import.meta.dirname, "..");
const common: BuildOptions = {
  bundle: true,
  platform: "node",
  format: "cjs",
  target: "node22",
  external: ["electron"],
  sourcemap: true,
  logLevel: "info",
};

await Promise.all([
  build({ ...common, entryPoints: [path.join(root, "src/main.ts")], outfile: path.join(root, "dist/main.cjs") }),
  build({ ...common, entryPoints: [path.join(root, "src/preload.ts")], outfile: path.join(root, "dist/preload.cjs") }),
  // The packaged app's entry: the shell, or the render.webcodecs runtime (src/render-runtime.ts).
  build({ ...common, entryPoints: [path.join(root, "src/entry.ts")], outfile: path.join(root, "dist/entry.cjs") }),
]);
