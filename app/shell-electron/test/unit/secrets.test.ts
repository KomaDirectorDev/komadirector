// The shell's secret store without Electron: encrypted on disk, never plain text; refused without encryption.
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { SECRETS_FILE, SecretStore } from "../../src/secrets.ts";
import { fakeEncryptor } from "../fake-encryptor.ts";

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
