// The update feed's YAML (latest.yml) as electron-updater reads it, with the YAML parser that ships in the app:
// a normal feed is read in full, and a feed made to use up the memory (GHSA-2xrw-5p2q-h55j) stays small.
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { parseUpdateInfo } from "electron-updater/out/providers/Provider.js";

const FEED_URL = new URL("https://updates.example.com/latest.yml");
const read = (yaml: string) => parseUpdateInfo(yaml, "latest.yml", FEED_URL);

describe("update feed YAML", () => {
  it("reads the feed that electron-builder writes", () => {
    const info = read(
      [
        "version: 0.2.0",
        "files:",
        "  - url: KomaDirector-0.2.0-win-x64-setup.exe",
        "    sha512: c2hhNTEy",
        "    size: 123456",
        "path: KomaDirector-0.2.0-win-x64-setup.exe",
        "sha512: c2hhNTEy",
        "releaseDate: '2027-01-02T00:00:00.000Z'",
        "",
      ].join("\n"),
    );
    assert.equal(info.version, "0.2.0");
    assert.deepEqual(info.files, [{ url: "KomaDirector-0.2.0-win-x64-setup.exe", sha512: "c2hhNTEy", size: 123456 }]);
    assert.equal(info.releaseDate, "2027-01-02T00:00:00.000Z");
  });

  it("does not multiply a text that a key repeats through aliases", () => {
    const text = "x".repeat(1000);
    const yaml = `version: 0.2.0\ntext: &a ${text}\n? [${Array(1000).fill("*a").join(", ")}]\n: 1\n`;
    const longestKey = Math.max(...Object.keys(read(yaml)).map((key) => key.length));
    assert.ok(longestKey <= yaml.length, `a feed of ${yaml.length} characters made a key of ${longestKey}`);
  });
});
