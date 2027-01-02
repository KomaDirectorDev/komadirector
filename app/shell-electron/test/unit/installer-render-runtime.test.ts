// The packaged app runs the render.webcodecs runtime with its own executable: the shell
// tells the core where it is, and the entry dispatches when started with the renderer's entry.
import assert from "node:assert/strict";
import path from "node:path";
import { describe, it } from "node:test";
import {
  WEBCODECS_ELECTRON_ENV,
  WEBCODECS_ENTRY_ENV,
  isRenderInvocation,
  packagedRenderEntry,
  packagedRenderEnv,
} from "../../src/render-runtime.ts";

const resources = path.resolve("/install/KomaDirector/resources");
const exe = path.resolve("/install/KomaDirector/KomaDirector.exe");
const entry = packagedRenderEntry(resources);

describe("packaged render runtime", () => {
  it("keeps the renderer unpacked next to the asar", () => {
    assert.equal(entry, path.join(resources, "app.asar.unpacked", "render-webcodecs", "dist", "main.cjs"));
  });

  it("gives the core the app's executable and the renderer's entry", () => {
    assert.deepEqual(packagedRenderEnv(exe, resources), { [WEBCODECS_ELECTRON_ENV]: exe, [WEBCODECS_ENTRY_ENV]: entry });
  });

  it("runs the renderer only when its entry is the first argument", () => {
    assert.equal(isRenderInvocation([exe, entry, "--probe", "--profile", "/tmp/p"], entry), true);
    assert.equal(isRenderInvocation([exe, entry, "--request", "/tmp/r.json"], entry), true);
    assert.equal(isRenderInvocation([exe], entry), false);
    assert.equal(isRenderInvocation([exe, "--probe"], entry), false);
    assert.equal(isRenderInvocation([exe, "relative/main.cjs"], entry), false);
    assert.equal(isRenderInvocation([exe, "--x", entry], entry), false);
    assert.equal(isRenderInvocation([exe, path.join(resources, "other.cjs")], entry), false);
  });

  it("compares paths without case on Windows and macOS only", () => {
    const upper = entry.toUpperCase();
    assert.equal(isRenderInvocation([exe, upper], entry, "win32"), true);
    assert.equal(isRenderInvocation([exe, upper], entry, "darwin"), true);
    if (upper !== entry) assert.equal(isRenderInvocation([exe, upper], entry, "linux"), false);
  });
});
