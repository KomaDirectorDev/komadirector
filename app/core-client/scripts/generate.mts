/**
 * Regenerate the typed core client: `npm run generate` (from app/ or app/core-client/).
 *
 * 1. Export the core's OpenAPI spec (`uv run python -m komadirector openapi`), unless `--no-core`.
 * 2. Generate `src/generated/core-api.ts` from `core/openapi.json` with openapi-typescript.
 *
 * `--check` changes nothing: it fails when the generated file is stale (used by `npm test`).
 */
import { spawnSync } from "node:child_process";
import { readFile, writeFile } from "node:fs/promises";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

import openapiTS, { astToString } from "openapi-typescript";

const here = dirname(fileURLToPath(import.meta.url));
const clientDir = join(here, "..");
const coreDir = join(clientDir, "..", "..", "core");
const specPath = join(coreDir, "openapi.json");
const outPath = join(clientDir, "src", "generated", "core-api.ts");

const check = process.argv.includes("--check");
const skipCore = check || process.argv.includes("--no-core");

if (!skipCore) {
  const result = spawnSync("uv", ["run", "python", "-m", "komadirector", "openapi"], {
    cwd: coreDir,
    stdio: "inherit",
    windowsHide: true,
  });
  if (result.status !== 0) {
    console.error("exporting the core's OpenAPI spec failed (is uv installed? try --no-core)");
    process.exit(result.status ?? 1);
  }
}

const spec = JSON.parse(await readFile(specPath, "utf8")) as { info?: { version?: unknown } };
const apiVersion = String(spec.info?.version ?? "");
if (!apiVersion) {
  console.error(`${specPath} has no info.version`);
  process.exit(1);
}
const ast = await openapiTS(spec as Parameters<typeof openapiTS>[0], {
  alphabetize: true,
  defaultNonNullable: false, // a field with a default may be left out of a request
  exportType: true,
});
const header = [
  "// Generated from core/openapi.json by app/core-client/scripts/generate.mts. Do not edit.",
  "// Regenerate: `npm run generate` in app/.",
  "",
].join("\n");
const versionLine = [
  "/** The API version these types describe (the core's `API_VERSION`). */",
  `export const API_VERSION = ${JSON.stringify(apiVersion)};`,
  "",
].join("\n");
const generated = header + versionLine + astToString(ast).replaceAll("\r\n", "\n");

const shown = relative(process.cwd(), outPath);
if (check) {
  const current = await readFile(outPath, "utf8").catch(() => "");
  if (current.replaceAll("\r\n", "\n") !== generated) {
    console.error(`${shown} is stale: run \`npm run generate\` in app/ and commit the result`);
    process.exit(1);
  }
  console.log(`${shown} is up to date`);
} else {
  await writeFile(outPath, generated, "utf8");
  console.log(`wrote ${shown}`);
}
