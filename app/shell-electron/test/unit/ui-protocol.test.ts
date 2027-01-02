// The komadirector://ui file mapping and its CSP, without Electron.
import assert from "node:assert/strict";
import { mkdir, mkdtemp, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { UI_CSP, resolveUiFile } from "../../src/ui-protocol.ts";

let root: string;
let dist: string;

before(async () => {
  root = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-ui-protocol-")));
  dist = path.join(root, "dist");
  await mkdir(path.join(dist, "assets"), { recursive: true });
  await writeFile(path.join(dist, "index.html"), "<!doctype html>");
  await writeFile(path.join(dist, "assets", "app.js"), "");
  await writeFile(path.join(root, "secret.txt"), "outside");
});
after(async () => {
  await rm(root, { recursive: true, force: true });
});

test("serves files inside the UI folder; the root is index.html", () => {
  assert.equal(resolveUiFile(dist, "komadirector://ui/"), path.join(dist, "index.html"));
  assert.equal(resolveUiFile(dist, "komadirector://ui/assets/app.js?v=1"), path.join(dist, "assets", "app.js"));
  assert.equal(resolveUiFile(dist, "komadirector://ui/assets/%61pp.js"), path.join(dist, "assets", "app.js"));
});

test("refuses directories, missing files, other hosts, traversal and bad encodings", () => {
  for (const url of [
    "komadirector://ui/assets",
    "komadirector://ui/assets/",
    "komadirector://ui/missing.js",
    "komadirector://other/index.html",
    "komadirector://ui/%2e%2e/secret.txt",
    "komadirector://ui/assets/%2e%2e%2f%2e%2e%2fsecret.txt",
    "komadirector://ui/%E0%A4%A",
    "komadirector://ui/index.html%00.png",
  ]) {
    assert.equal(resolveUiFile(dist, url), null, url);
  }
});

test("a symlink inside the folder that points outside is refused", async (t) => {
  try {
    await symlink(path.join(root, "secret.txt"), path.join(dist, "link.txt"));
    await symlink(root, path.join(dist, "up"), "dir");
  } catch {
    t.skip("this OS refuses to create symlinks here");
    return;
  }
  assert.equal(resolveUiFile(dist, "komadirector://ui/link.txt"), null);
  assert.equal(resolveUiFile(dist, "komadirector://ui/up/secret.txt"), null);
});

test("the CSP allows no inline script, no eval and no foreign origin", () => {
  const directives: Record<string, string[]> = Object.fromEntries(UI_CSP.split("; ").map((d) => [d.split(" ")[0]!, d.split(" ").slice(1)]));
  assert.deepEqual(directives["script-src"], ["'self'"]);
  assert.deepEqual(directives["default-src"], ["'none'"]);
  assert.deepEqual(directives["object-src"], ["'none'"]);
  for (const sources of Object.values(directives)) {
    for (const source of sources) {
      assert.ok(!/unsafe-eval|https?:\/\/(?!127\.0\.0\.1:\*)|^\*$/.test(source), `unexpected source ${source}`);
    }
  }
});
