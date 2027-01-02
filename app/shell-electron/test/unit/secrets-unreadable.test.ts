// secrets.json that is there but cannot be read right now: kept, never "no secrets". Without Electron.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { SecretsHandOver } from "@komadirector/shell-contract";
import { SECRETS_FILE, SecretStore, type SecretsIo } from "../../src/secrets.ts";
import { fakeEncryptor } from "../fake-encryptor.ts";

const TOKEN = "KOMADIRECTOR_COMFYUI_TOKEN";
const KEY = "GEMINI_API_KEY";

/** Reads that are refused while `on`; pauses only count, so no test waits. */
class Refusal implements SecretsIo {
  on = true;
  pauses = 0;
  /** Lets the file go after this many pauses. */
  freeAfter = Infinity;

  readText(file: string): string {
    if (this.on) throw Object.assign(new Error(`EBUSY: resource busy or locked, open '${file}'`), { code: "EBUSY" });
    return readFileSync(file, "utf8");
  }

  pause(): Promise<void> {
    this.pauses += 1;
    if (this.pauses >= this.freeAfter) this.on = false;
    return Promise.resolve();
  }
}

describe("secrets.json that cannot be read", () => {
  let dir: string;
  let count = 0;
  before(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "komadirector-secrets-unreadable-"));
  });
  after(async () => {
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  });

  /** A file with two stored secrets, as an earlier run of the app left it. */
  async function stored(): Promise<string> {
    const file = path.join(dir, String(count++), SECRETS_FILE);
    const store = new SecretStore(file, fakeEncryptor());
    await store.set(TOKEN, "token-1");
    await store.set(KEY, "key-1");
    return file;
  }

  /** The store says why, without a path or a value. */
  const refusedWith = (text: RegExp) => (e: Error) => {
    assert.equal(e.name, "ShellError");
    assert.match(e.message, text);
    assert.ok(!e.message.includes(dir) && !e.message.includes("EBUSY") && !e.message.includes("token-"));
    return true;
  };

  test("a change is refused, the file is kept, and its values count once it can be read", async () => {
    const file = await stored();
    const before = await readFile(file);
    const io = new Refusal();
    const store = new SecretStore(file, fakeEncryptor(), io);
    await assert.rejects(store.set(TOKEN, "token-2"), refusedWith(/^Nothing was changed/));
    assert.ok(io.pauses > 0);
    await assert.rejects(store.clear(TOKEN), refusedWith(/^Nothing was changed/));
    await assert.rejects(store.values(), refusedWith(/cannot be read right now/));
    await assert.rejects(store.stored(), refusedWith(/cannot be read right now/));
    assert.deepEqual(await readFile(file), before);
    io.on = false;
    assert.deepEqual(await store.values(), { [TOKEN]: "token-1", [KEY]: "key-1" });
    await store.clear(TOKEN);
    assert.deepEqual(await store.values(), { [KEY]: "key-1" });
  });

  test("a file refused for a moment is read and changed", async () => {
    const file = await stored();
    const io = new Refusal();
    io.freeAfter = 3;
    const store = new SecretStore(file, fakeEncryptor(), io);
    await store.set(TOKEN, "token-2");
    assert.equal(io.pauses, 3);
    assert.deepEqual(await store.values(), { [TOKEN]: "token-2", [KEY]: "key-1" });
  });

  test("two changes that wait for the file keep each other's secret", async () => {
    const file = path.join(dir, "both", SECRETS_FILE);
    const io = new Refusal();
    io.freeAfter = 4;
    const store = new SecretStore(file, fakeEncryptor(), io);
    await Promise.all([store.set(TOKEN, "token-1"), store.set(KEY, "key-1")]);
    assert.deepEqual(await store.values(), { [TOKEN]: "token-1", [KEY]: "key-1" });
  });

  test("a Remove that waits never undoes the Replace asked for after it", async () => {
    const file = await stored();
    const resume: (() => void)[] = [];
    const io = new Refusal();
    io.pause = () => new Promise((resolve) => { resume.push(resolve); });
    const store = new SecretStore(file, fakeEncryptor(), io);
    const removed = store.clear(TOKEN);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(resume.length, 1);
    io.on = false; // the file is free before the Remove tries again
    const replaced = store.set(TOKEN, "token-2");
    await new Promise((resolve) => setImmediate(resolve));
    resume.shift()!();
    await Promise.all([removed, replaced]);
    assert.deepEqual(await store.values(), { [TOKEN]: "token-2", [KEY]: "key-1" });
  });

  test("a refused change does not block the next one", async () => {
    const file = await stored();
    const io = new Refusal();
    io.freeAfter = 21; // the first change gives up after 20 pauses
    const store = new SecretStore(file, fakeEncryptor(), io);
    const refused = assert.rejects(store.clear(TOKEN), refusedWith(/^Nothing was changed/));
    await store.set(KEY, "key-2");
    await refused;
    assert.deepEqual(await store.values(), { [TOKEN]: "token-1", [KEY]: "key-2" });
  });

  test("a secret cleared just before the file is refused does not stay in the core", async () => {
    const file = await stored();
    const io = new Refusal();
    io.on = false;
    const store = new SecretStore(file, fakeEncryptor(), io);
    await store.clear(TOKEN);
    io.on = true;
    assert.deepEqual(await store.values(), { [KEY]: "key-1" });
  });

  test("a core that started meanwhile gets the secrets later, and none is taken from it", async () => {
    const file = await stored();
    const io = new Refusal();
    const store = new SecretStore(file, fakeEncryptor(), io);
    const sent: unknown[] = [];
    const waiting: (() => void)[] = [];
    const core = { baseUrl: "http://127.0.0.1:1", token: "t" };
    const answer = ((_url: string, init: RequestInit) => {
      sent.push(JSON.parse(init.body as string));
      return Promise.resolve(new Response("{}"));
    }) as typeof fetch;
    const handOver = new SecretsHandOver(() => store.values(), answer, (action) => waiting.push(action));
    const settled = () => new Promise((resolve) => setImmediate(resolve));

    await handOver.coreReady(core); // never throws
    await assert.rejects(handOver.sync()); // nothing is sent as "removed"
    waiting.shift()!();
    await settled();
    assert.deepEqual(sent, []);
    assert.equal(waiting.length, 1, "it tries again");
    io.on = false;
    waiting.shift()!();
    await settled();
    assert.deepEqual(sent, [{ [TOKEN]: "token-1", [KEY]: "key-1" }]);
    assert.equal(waiting.length, 0);
  });

  test("a file another program really holds is kept", { skip: process.platform !== "win32" }, async () => {
    const file = await stored();
    const before = await readFile(file);
    // Opened without sharing; it lets go when its input ends. The window is never shown.
    const script = "$f = [IO.File]::Open($env:HELD_FILE, 'Open', 'Read', 'None'); 'held'; [void][Console]::In.ReadLine(); $f.Close()";
    const holder = spawn("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", script], {
      env: { ...process.env, HELD_FILE: file },
      stdio: ["pipe", "pipe", "inherit"],
      windowsHide: true,
    });
    const exited = once(holder, "exit");
    const store = new SecretStore(file, fakeEncryptor(), { readText: (f) => readFileSync(f, "utf8"), pause: () => Promise.resolve() });
    try {
      await Promise.race([once(holder.stdout, "data"), exited.then(() => assert.fail("the holder ended early"))]);
      await assert.rejects(store.set(TOKEN, "token-2"), refusedWith(/^Nothing was changed/));
      await assert.rejects(store.clear(TOKEN), refusedWith(/^Nothing was changed/));
    } finally {
      holder.stdin.end("\n");
      await exited;
    }
    assert.deepEqual(await readFile(file), before);
    assert.deepEqual(await store.values(), { [TOKEN]: "token-1", [KEY]: "key-1" });
  });
});
