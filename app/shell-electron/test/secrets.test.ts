// The Electron shell's secret store: encrypted on disk, never plain text, kept across a restart,
// handed to the core; refused when the OS offers no encryption. The window never takes focus.
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { BridgeResult, CoreStatus, Json, SecretsStatus } from "@komadirector/shell-contract";
import type { Page } from "playwright-core";
import { SECRETS_FILE, SecretStore } from "../src/secrets.ts";
import { fakeEncryptor } from "./fake-encryptor.ts";
import { type Launched, launch } from "./launch.ts";

const NAME = "KOMADIRECTOR_COMFYUI_TOKEN";

describe("SecretStore", () => {
  let dir: string;
  before(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "komadirector-secrets-"));
  });
  after(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  test("stores encrypted values, reads them back, clears them", async () => {
    const file = path.join(dir, "a", SECRETS_FILE);
    const store = new SecretStore(file, fakeEncryptor());
    assert.deepEqual(await store.values(), {});
    await store.set(NAME, " token-1234 ");
    await store.set("GEMINI_API_KEY", "key-5678");
    assert.deepEqual(await store.values(), { [NAME]: "token-1234", GEMINI_API_KEY: "key-5678" });
    const text = await readFile(file, "utf8");
    assert.ok(!text.includes("token-1234") && !text.includes("key-5678"));
    assert.deepEqual((await new SecretStore(file, fakeEncryptor()).stored()).sort(), ["GEMINI_API_KEY", NAME]);
    await store.clear(NAME);
    assert.deepEqual(await store.stored(), ["GEMINI_API_KEY"]);
    await store.clear("GEMINI_API_KEY");
    assert.equal(existsSync(file), false);
    assert.deepEqual(await readdir(path.dirname(file)), []);
  });

  test("refuses to store without encryption, and reads nothing", async () => {
    const file = path.join(dir, "b", SECRETS_FILE);
    const encryptor = fakeEncryptor();
    const store = new SecretStore(file, encryptor);
    await store.set(NAME, "kept");
    encryptor.available = false;
    assert.equal(store.available, false);
    await assert.rejects(store.set(NAME, "plain"), { name: "ShellError", type: "NotSupported" });
    assert.deepEqual(await store.values(), {});
    assert.ok(!(await readFile(file, "utf8")).includes("plain"));
    await store.clear(NAME); // clearing still works
    assert.equal(existsSync(file), false);
  });

  test("ignores entries that do not decrypt, unknown names and a damaged file", async () => {
    const file = path.join(dir, "c", SECRETS_FILE);
    const store = new SecretStore(file, fakeEncryptor());
    await store.set(NAME, "ok");
    const contents = JSON.parse(await readFile(file, "utf8")) as { secrets: Record<string, string> };
    contents.secrets.GEMINI_API_KEY = Buffer.from("foreign").toString("base64");
    contents.secrets.OTHER = contents.secrets[NAME]!;
    await writeFile(file, JSON.stringify(contents));
    assert.deepEqual(await store.values(), { [NAME]: "ok" });
    await writeFile(file, "{ not json");
    assert.deepEqual(await store.values(), {});
    await store.set(NAME, "again");
    assert.deepEqual(await store.values(), { [NAME]: "again" });
  });
});

type TestWindow = Window & { komaDirectorShell: { invoke(c: string, a: Json): Promise<BridgeResult> } };

async function invoke(page: Page, command: string, args: Json = null): Promise<BridgeResult> {
  return (await page.evaluate(
    ([c, a]: [string, unknown]) => (window as unknown as TestWindow).komaDirectorShell.invoke(c, a as Json),
    [command, args] as [string, unknown],
  )) as BridgeResult;
}

async function readyCore(page: Page): Promise<CoreStatus> {
  const deadline = Date.now() + 30_000;
  for (;;) {
    const result = await invoke(page, "core.status");
    assert.ok(result.ok);
    const status = result.value as CoreStatus;
    if (status.state !== "starting") return status;
    if (Date.now() > deadline) throw new Error("the core did not start");
    await new Promise((r) => setTimeout(r, 100));
  }
}

async function coreSource(page: Page): Promise<string> {
  const { endpoint, message } = await readyCore(page);
  assert.ok(endpoint, message ?? "no core");
  const response = await fetch(`${endpoint.baseUrl}/connections`, { headers: { Authorization: `Bearer ${endpoint.token}` } });
  const body = (await response.json()) as { secrets: Record<string, { source: string }> };
  return body.secrets[NAME]!.source;
}

describe("Electron secret store", () => {
  let userData: string;
  let shell: Launched | undefined;
  const value = `electron-secret-${Math.random().toString(36).slice(2)}`;
  const env = process.env[NAME] ? "env" : null;

  before(async () => {
    userData = await mkdtemp(path.join(tmpdir(), "komadirector-electron-secrets-"));
  });
  after(async () => {
    await shell?.close();
    await rm(userData, { recursive: true, force: true, maxRetries: 5 });
  });

  test("an encrypted secret survives a restart and reaches the core", async (t) => {
    shell = await launch({}, { userData });
    const status = await invoke(shell.page, "secrets.status");
    assert.ok(status.ok);
    if (!(status.value as SecretsStatus).available) {
      await shell.close();
      shell = undefined;
      t.skip("no OS encryption on this machine (the refusal is tested below)");
      return;
    }
    const set = await invoke(shell.page, "secrets.set", { name: NAME, value });
    assert.ok(set.ok, JSON.stringify(set));
    const file = await readFile(path.join(userData, SECRETS_FILE));
    assert.ok(!file.includes(value), "the file holds the plain secret");
    assert.ok(!file.includes(Buffer.from(value, "utf16le")), "the file holds the plain secret (UTF-16)");
    await shell.close();

    shell = await launch({}, { userData });
    const again = await invoke(shell.page, "secrets.status");
    assert.ok(again.ok);
    assert.equal((again.value as SecretsStatus).secrets[NAME].set, true);
    assert.equal(await coreSource(shell.page), env ?? "stored");
    assert.ok((await invoke(shell.page, "secrets.clear", { name: NAME })).ok);
    assert.equal(await coreSource(shell.page), env ?? "none");
    assert.equal(existsSync(path.join(userData, SECRETS_FILE)), false);
    await shell.close();
    shell = undefined;
  });

  test("without OS encryption nothing is stored", async () => {
    shell = await launch({}, { userData });
    await shell.app.evaluate(({ safeStorage }) => {
      safeStorage.isEncryptionAvailable = () => false;
    });
    const status = await invoke(shell.page, "secrets.status");
    assert.ok(status.ok);
    assert.equal((status.value as SecretsStatus).available, false);
    const set = await invoke(shell.page, "secrets.set", { name: NAME, value });
    assert.ok(!set.ok);
    assert.equal(set.error.type, "NotSupported");
    assert.match(set.error.message, /environment variable/);
    assert.equal(existsSync(path.join(userData, SECRETS_FILE)), false);
    assert.equal(await coreSource(shell.page), env ?? "none");
    await shell.close();
    shell = undefined;
  });
});
