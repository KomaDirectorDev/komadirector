// The preview's clip decoders with the browser APIs they use stubbed: fetch, createImageBitmap,
// ImageDecoder and a video element.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { openPreviewClip } from "../../src/workspaces/timeline/clip-reader.ts";

type Globals = Record<string, unknown>;
const globals = globalThis as unknown as Globals;
const saved = new Map<string, unknown>();
function stub(name: string, value: unknown): void {
  if (!saved.has(name)) saved.set(name, globals[name]);
  globals[name] = value;
}
afterEach(() => {
  for (const [name, value] of saved) {
    if (value === undefined) delete globals[name];
    else globals[name] = value;
  }
  saved.clear();
});

const closed: string[] = [];
const bitmap = (name: string) => ({ name, close: () => closed.push(name) });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function serve(ok = true): string[] {
  const asked: string[] = [];
  stub("fetch", async (url: string) => {
    asked.push(url);
    return { ok, blob: async () => new Blob(["clip"]) };
  });
  return asked;
}

test("a GIF without ImageDecoder shows its first frame for every frame", async () => {
  serve();
  stub("ImageDecoder", undefined);
  let made = 0;
  stub("createImageBitmap", async (source: unknown) => bitmap(source instanceof Blob ? "first" : `copy${++made}`));
  let updates = 0;
  const clip = await openPreviewClip("u", "runs/a/clip.gif", 8, new AbortController().signal, () => updates++);
  clip.request(3);
  await tick();
  assert.equal(updates, 1);
  assert.equal((clip.peek(3)?.image as unknown as { name: string }).name, "copy1");
  assert.equal(clip.peek(3)?.exact, true);
  clip.close();
  assert.ok(closed.includes("first"));
});

test("a WebP with ImageDecoder decodes the frame asked for, within its frame count", async () => {
  serve();
  const decoded: number[] = [];
  class FakeDecoder {
    static isTypeSupported = async (type: string) => type === "image/webp";
    tracks = { ready: Promise.resolve(), selectedTrack: { frameCount: 4 } };
    constructor(init: { type: string }) {
      assert.equal(init.type, "image/webp");
    }
    async decode({ frameIndex }: { frameIndex: number }) {
      decoded.push(frameIndex);
      return { image: { close: () => closed.push(`frame${frameIndex}`) } };
    }
    close() {
      closed.push("decoder");
    }
  }
  stub("ImageDecoder", FakeDecoder);
  stub("createImageBitmap", async () => bitmap("webp"));
  const clip = await openPreviewClip("u", "runs/a/clip.WEBP", 8, new AbortController().signal, () => undefined);
  clip.request(9);
  await tick();
  await tick();
  assert.deepEqual(decoded, [3], "past the end: the last frame");
  assert.ok(closed.includes("frame3"));
  clip.close();
  assert.ok(closed.includes("decoder"));
});

class FakeVideo extends EventTarget {
  muted = false;
  preload = "";
  playsInline = false;
  duration = 1;
  private time = 0;
  failing = false;
  set src(_url: string) {
    setTimeout(() => this.dispatchEvent(new Event(this.failing ? "error" : "loadeddata")), 0);
  }
  get currentTime() {
    return this.time;
  }
  set currentTime(value: number) {
    this.time = value;
    setTimeout(() => this.dispatchEvent(new Event("seeked")), 0);
  }
  removeAttribute() {}
  load() {}
}

test("an MP4 seeks a hidden video to the middle of each frame", async () => {
  serve();
  const video = new FakeVideo();
  stub("document", { createElement: (tag: string) => (assert.equal(tag, "video"), video) });
  const times: number[] = [];
  stub("createImageBitmap", async (source: FakeVideo) => (times.push(source.currentTime), bitmap(`t${source.currentTime}`)));
  const revoked: string[] = [];
  stub("URL", Object.assign(Object.create(URL) as object, { createObjectURL: () => "blob:clip", revokeObjectURL: (u: string) => revoked.push(u) }));
  const clip = await openPreviewClip("u", "runs/a/clip.mp4", 10, new AbortController().signal, () => undefined);
  assert.equal(video.muted, true);
  clip.request(2);
  await tick();
  await tick();
  await tick();
  clip.request(40); // past the end: just before it
  for (let i = 0; i < 4; i++) await tick();
  assert.deepEqual(times, [0.25, 0.999]);
  clip.close();
  assert.deepEqual(revoked, ["blob:clip"]);
});

test("a video that does not load, a failed request and an aborted open are errors", async () => {
  serve();
  const video = new FakeVideo();
  video.failing = true;
  stub("document", { createElement: () => video });
  const revoked: string[] = [];
  stub("URL", Object.assign(Object.create(URL) as object, { createObjectURL: () => "blob:x", revokeObjectURL: (u: string) => revoked.push(u) }));
  await assert.rejects(openPreviewClip("u", "a.webm", 10, new AbortController().signal, () => undefined), /does not play/);
  assert.deepEqual(revoked, ["blob:x"]);

  serve(false);
  await assert.rejects(openPreviewClip("u", "a.gif", 10, new AbortController().signal, () => undefined), /Clip request failed/);

  serve();
  stub("ImageDecoder", undefined);
  stub("createImageBitmap", async () => bitmap("aborted"));
  const abort = new AbortController();
  abort.abort();
  await assert.rejects(openPreviewClip("u", "a.gif", 10, abort.signal, () => undefined), /aborted/);
  assert.ok(closed.includes("aborted"));
});
