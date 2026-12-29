// Entry of the packaged app: runs the shell (main.cjs), or the render.webcodecs runtime when
// the core's render plugin started this executable with the renderer's entry as its first argument
// (`render-runtime.ts`). Development runs start main.cjs directly.
import { createRequire } from "node:module";
import path from "node:path";
import { isRenderInvocation, packagedRenderEntry } from "./render-runtime.ts";

const renderEntry = packagedRenderEntry(process.resourcesPath);
const target = isRenderInvocation(process.argv, renderEntry) ? renderEntry : path.join(__dirname, "main.cjs");
// Loaded at run time, not bundled: each file is its own esbuild bundle.
createRequire(__filename)(target);
