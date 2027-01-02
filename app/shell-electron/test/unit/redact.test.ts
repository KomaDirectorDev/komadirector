// Log redaction in the shell: the same cases as the core (core/tests/fixtures/redaction-cases.json).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";
import {
  CONTINUATION_NOTE,
  MAX_CHILD_LINE_CHARS,
  NESTED_ESCAPE_NOTE,
  REDACTED,
  childText,
  redact,
  registerEnvSecrets,
  registerSecret,
} from "../../src/redact.ts";

interface Case {
  name: string;
  input: string;
  gone: string[];
  kept?: string[];
  register?: string[];
  /** Each key in the input is replaced by its string repeated the given number of times. */
  expand?: Record<string, [string, number]>;
}
const casesFile = path.resolve(import.meta.dirname, "../../../../core/tests/fixtures/redaction-cases.json");
const { cases } = JSON.parse(readFileSync(casesFile, "utf8")) as { cases: Case[] };
// '~' keeps token-shaped strings out of the repository; it is removed before use.
const unmark = (text: string): string => text.replaceAll("~", "");

describe("redact: cases shared with the core", () => {
  for (const c of cases) {
    test(c.name, () => {
      for (const value of c.register ?? []) registerSecret(unmark(value));
      let input = unmark(c.input);
      for (const [key, [part, times]] of Object.entries(c.expand ?? {})) input = input.replaceAll(key, part.repeat(times));
      const out = redact(input);
      for (const secret of c.gone) assert.ok(!out.includes(unmark(secret)), out);
      for (const kept of c.kept ?? []) assert.ok(out.includes(unmark(kept)), out);
      if (c.gone.length) assert.ok(out.includes(REDACTED), out);
    });
  }
});

describe("redact: registered values", () => {
  test("a registered value is replaced anywhere; short ones only as a whole token", () => {
    registerSecret("shell-known-value-0001");
    registerSecret("ab");
    assert.equal(redact("x shell-known-value-0001 y ab, xaby"), `x ${REDACTED} y ${REDACTED}, xaby`);
  });

  test("URL- and JSON-escaped forms of a registered value are replaced too", () => {
    registerSecret("shell sp+ce/é'1");
    const out = redact("a=shell%20sp%2Bce%2F%C3%A9%271 b=shell+sp%2Bce%2F%C3%A9%271 c=\"shell sp+ce/\\u00e9'1\"");
    assert.ok(!out.includes("sp%2Bce") && !out.includes("sp+ce"), out);
  });

  test("each line of a multi-line value, the value without trailing space, lower-case escapes", () => {
    registerSecret("shell-multi-head-0010\nshell-second-part-0011\n");
    registerSecret("shell trail/ing 0012  ");
    const out = redact("a shell-second-part-0011 b shell-multi-head-0010 c shell%20trail%2fing%200012 d shell trail/ing 0012");
    for (const fragment of ["0010", "0011", "0012"]) assert.ok(!out.includes(fragment), out);
  });

  test("a secret containing another is replaced whole; regex characters are literal", () => {
    registerSecret("in.ner+1");
    registerSecret("out-in.ner+1-tail");
    assert.equal(redact("[out-in.ner+1-tail] inXner+1"), `[${REDACTED}] inXner+1`);
  });

  test("secret environment variables are registered by name", () => {
    registerEnvSecrets({ SOME_SERVICE_TOKEN: "env-tok-value-77", KOMADIRECTOR_COMFYUI_TOKEN: "comfy-env-77", HOME: "/home/x" }, ["KOMADIRECTOR_COMFYUI_TOKEN"]);
    const out = redact("env-tok-value-77 comfy-env-77 /home/x");
    assert.ok(!out.includes("value-77") && !out.includes("comfy-env-77") && out.includes("/home/x"), out);
  });
});

describe("redact: stays linear on long hostile lines", () => {
  const hostile = [
    `${"x".repeat(100_000)}=`,
    `${"a".repeat(100_000)}token=`,
    `Authorization: x${"\n y".repeat(30_000)}`,
    '\\"'.repeat(30_000),
    `https://${"u".repeat(100_000)}@h`,
    "a.b-c_d".repeat(30_000),
    "token".repeat(40_000),
    `${"x_token_y.".repeat(20_000)}=`,
    "--token-ish".repeat(15_000),
    `${`api_key${"-".repeat(50)}`.repeat(3_000)}:`,
    `https://${"u".repeat(100_000)}`,
    // A hyphen after a dot inside one token is not a new flag start (no keyword anywhere).
    ` -a${".-a".repeat(40_000)}`,
    `x${".-".repeat(50_000)} v`,
    `--a${".--b".repeat(30_000)} value`,
  ];
  for (const line of hostile) {
    test(line.slice(0, 20), () => {
      const started = performance.now();
      redact(line);
      assert.ok(performance.now() - started < 2_000);
    });
  }
});

describe("childText: child output the redactor cannot parse is left out (R3-B3)", () => {
  test("continuation lines and nested escaped quotes become notes; other lines stay", () => {
    const input = [
      "the core exited (1)",
      "  response=folded-marker",
      "\tnonce=tab-marker",
      "Authorization: Digest a=1\r response=cr-marker",
      String.raw`{\"x\": \"{\\\"client_secret\\\": \\\"a\\\\\\\"nested-marker\\\"}\"}`,
      String.raw`{\"plain\": 1}`,
      "",
      "last line",
    ].join("\n");
    assert.deepEqual(childText(input).split("\n"), [
      "the core exited (1)",
      CONTINUATION_NOTE,
      NESTED_ESCAPE_NOTE,
      String.raw`{\"plain\": 1}`,
      "last line",
    ]);
    assert.equal(childText("x".repeat(MAX_CHILD_LINE_CHARS + 1)), `(a line of ${MAX_CHILD_LINE_CHARS + 1} characters, not logged)`);
  });
});
