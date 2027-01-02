// The packaged app's smoke test must end by itself on an app that freezes or goes away. Tried on stand-ins that
// run in Node, so no Electron is started; the passing case is the CI step that starts the packaged app.
import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { type TestContext, test } from "node:test";
import { smokeApp } from "../../scripts/smoke-app.mts";

/**
 * Runs the check on a stand-in with this source, which has `connectMs` to answer; resolves to the result, the output,
 * and the stand-in's arguments.
 */
async function smoke(t: TestContext, source: string, cpuCompositing: boolean, connectMs: number): Promise<{ passed: boolean; output: string; args: string[] }> {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-smoke-test-"));
  t.after(() => rm(dir, { recursive: true, force: true, maxRetries: 5 }));
  const app = path.join(dir, "app.mts");
  await writeFile(app, `import { writeFileSync } from "node:fs";\nwriteFileSync(${JSON.stringify(path.join(dir, "args.json"))}, JSON.stringify(process.argv.slice(2)));\n${source}`);
  const lines: string[] = [];
  const keep = (...parts: unknown[]): void => void lines.push(parts.map(String).join(" "));
  t.mock.method(console, "log", keep);
  t.mock.method(console, "error", keep);
  const passed = await smokeApp([process.execPath, app], { cpuCompositing, limits: { connect: connectMs, record: 1_000 } });
  t.mock.restoreAll();
  return { passed, output: lines.join("\n"), args: JSON.parse(await readFile(path.join(dir, "args.json"), "utf8")) as string[] };
}

// As a frozen app may do it: the debugging port is open and takes the request, but the answer never comes.
const FROZEN = `
import { createServer } from "node:http";
const port = Number(process.argv.find((a) => a.startsWith("--remote-debugging-port="))!.split("=")[1]);
createServer(() => undefined).listen(port, "127.0.0.1");
`;

test("an app that never answers fails the smoke test in time, with the step it stopped at", { timeout: 90_000 }, async (t) => {
  const began = Date.now();
  const { passed, output, args } = await smoke(t, FROZEN, true, 15_000); // the stand-in must have started by then
  assert.equal(passed, false);
  assert.match(output, /failed at "connect to the app": no answer within 15 s/);
  assert.match(output, /recording the app before it is killed/);
  assert.ok(Date.now() - began < 50_000, `${Date.now() - began} ms`);
  assert.ok(args.includes("--disable-gpu-compositing"));
});

test("an app that ends by itself fails the smoke test at once, with its exit code", { timeout: 60_000 }, async (t) => {
  // Node must start and end within the limit, also on a busy machine; the test does not wait for it.
  const { passed, output, args } = await smoke(t, "process.exitCode = 34;\n", false, 30_000);
  assert.equal(passed, false);
  assert.match(output, /failed at "connect to the app": the app ended by itself \(exit code 34\)/);
  assert.doesNotMatch(output, /recording the app/);
  assert.ok(!args.includes("--disable-gpu-compositing"), "the product's setting unless asked otherwise");
});
