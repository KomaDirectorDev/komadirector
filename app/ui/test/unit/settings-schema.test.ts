import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  hasCapability,
  issuesToExtraErrors,
  normalizeSettingsSchema,
  pruneHiddenValues,
  reusedRunSettings,
  shownSettings,
} from "../../src/plugins/settingsSchema.ts";
import { settingsValidator as validator } from "../../src/plugins/validator.ts";

function deepFreeze<T>(value: T): T {
  if (value && typeof value === "object") {
    Object.freeze(value);
    for (const child of Object.values(value)) deepFreeze(child);
  }
  return value;
}

test("hasCapability checks plugin capabilities list", () => {
  const plugin = { capabilities: ["two_references", "mask"] };
  assert.equal(hasCapability(plugin, "mask"), true);
  assert.equal(hasCapability(plugin, "video_out"), false);
});

test("normalizeSettingsSchema clones without mutating, strips Draft 2020-12 $schema, and validates", () => {
  const raw = deepFreeze({
    $schema: "https://json-schema.org/draft/2020-12/schema",
    title: "TestSettings",
    type: "object",
    properties: {
      steps: { type: "integer", minimum: 1, maximum: 50, default: 20 },
    },
  });

  const normalized = normalizeSettingsSchema(raw, []);
  assert.equal("$schema" in normalized.schema, false);
  assert.equal(raw.$schema, "https://json-schema.org/draft/2020-12/schema");
  const result = validator.validateFormData({ steps: 20 }, normalized.schema);
  assert.deepEqual(result.errors, []);
});

test("normalizeSettingsSchema drops the root title and description (class name and docstring) but keeps field ones", () => {
  const raw = deepFreeze({
    title: "GeminiGenerateSettings",
    description: "Settings schema for ``generate.gemini``.",
    type: "object",
    properties: {
      model: { type: "string", title: "Model", description: "Gemini image generation model" },
    },
  });

  const { schema } = normalizeSettingsSchema(raw, []);
  assert.equal("title" in schema, false);
  assert.equal("description" in schema, false);
  assert.deepEqual((schema.properties as Record<string, unknown>)["model"], raw.properties.model);
  assert.equal(raw.title, "GeminiGenerateSettings");
});

test("normalizeSettingsSchema resolves $defs and unwraps nullable anyOf unions while updating required", () => {
  const raw = deepFreeze({
    $defs: {
      Sampler: {
        type: "string",
        enum: ["euler", "dpm"],
        title: "Sampler",
      },
      Nested: {
        type: "object",
        properties: {
          weight: { type: "number", default: 0.5 },
        },
      },
    },
    type: "object",
    required: ["sampler", "opt_str", "opt_null_first"],
    properties: {
      sampler: { $ref: "#/$defs/Sampler", default: "euler", description: "Sampler choice" },
      opt_str: {
        anyOf: [{ type: "string", minLength: 2 }, { type: "null" }],
        default: null,
        title: "Opt Str",
      },
      opt_null_first: {
        anyOf: [{ type: "null" }, { $ref: "#/$defs/Sampler" }],
        default: null,
      },
      nested: { $ref: "#/$defs/Nested" },
      multi_union: {
        anyOf: [{ type: "string" }, { type: "integer" }],
      },
    },
  });

  const { schema } = normalizeSettingsSchema(raw, []);
  const props = schema.properties as Record<string, Record<string, unknown>>;

  assert.equal("$defs" in schema, false);
  assert.deepEqual(props.sampler, {
    type: "string",
    enum: ["euler", "dpm"],
    title: "Sampler",
    default: "euler",
    description: "Sampler choice",
  });
  assert.deepEqual(props.opt_str, {
    type: "string",
    minLength: 2,
    title: "Opt Str",
  });
  assert.deepEqual(props.opt_null_first, {
    type: "string",
    enum: ["euler", "dpm"],
    title: "Sampler",
  });
  assert.equal(props.nested?.type, "object");
  assert.ok(Array.isArray(props.multi_union?.anyOf));
  assert.deepEqual(schema.required, ["sampler"]);
});

test("normalizeSettingsSchema hides capability-gated fields when missing and updates required", () => {
  const raw = deepFreeze({
    type: "object",
    required: ["prompt", "mask_feather", "ref_weight", "video_fps"],
    properties: {
      prompt: { type: "string" },
      mask_feather: {
        type: "integer",
        default: 8,
        "x-komadirector": { capability: "mask" },
      },
      ref_weight: {
        type: "number",
        default: 0.7,
        "x-komadirector": { requiresCapability: "two_references" },
      },
      video_fps: {
        type: "integer",
        default: 24,
        "x-komadirector-capability": "video_out",
      },
      nested: {
        type: "object",
        required: ["gated_child"],
        properties: {
          visible_child: { type: "string", default: "ok" },
          gated_child: { type: "boolean", "x-komadirector": { capability: "mask" } },
        },
      },
    },
  });

  const withoutMask = normalizeSettingsSchema(raw, ["two_references"]);
  const propsWithout = withoutMask.schema.properties as Record<string, Record<string, unknown>>;
  assert.deepEqual(Object.keys(propsWithout), ["prompt", "ref_weight", "nested"]);
  assert.deepEqual(withoutMask.hiddenFields, ["mask_feather", "video_fps", "nested.gated_child"]);
  assert.deepEqual(withoutMask.schema.required, ["prompt", "ref_weight"]);
  assert.equal("required" in (propsWithout.nested ?? {}), false);

  const withAll = normalizeSettingsSchema(raw, ["mask", "two_references", "video_out"]);
  assert.deepEqual(withAll.hiddenFields, []);
  assert.deepEqual(Object.keys(withAll.schema.properties ?? {}), [
    "prompt",
    "mask_feather",
    "ref_weight",
    "video_fps",
    "nested",
  ]);
  assert.deepEqual(withAll.schema.required, ["prompt", "mask_feather", "ref_weight", "video_fps"]);
});

test("normalizeSettingsSchema detects env-var fields and omits hidden env-var fields", () => {
  const raw = deepFreeze({
    type: "object",
    properties: {
      api_key_env: {
        type: "string",
        pattern: "^[A-Za-z_][A-Za-z0-9_]*$",
        "x-komadirector": "env-var",
      },
      org_token_env: {
        anyOf: [
          {
            type: "string",
            "x-komadirector": { kind: "env-var" },
          },
          { type: "null" },
        ],
        default: null,
      },
      gated_secret_env: {
        type: "string",
        "x-komadirector": { kind: "env-var", capability: "remote_api" },
      },
    },
  });

  const normalized = normalizeSettingsSchema(raw, []);
  assert.deepEqual(normalized.envVarFields, ["api_key_env", "org_token_env"]);
  assert.deepEqual(normalized.hiddenFields, ["gated_secret_env"]);
  const apiUi = normalized.uiSchema.api_key_env as Record<string, unknown>;
  const orgUi = normalized.uiSchema.org_token_env as Record<string, unknown>;
  assert.equal(typeof apiUi["ui:placeholder"], "string");
  assert.match(String(apiUi["ui:help"]), /environment variable name/i);
  assert.match(String(orgUi["ui:help"]), /environment variable name/i);
  assert.equal(normalized.uiSchema.gated_secret_env, undefined);
});

test("pruneHiddenValues removes top-level and nested hidden keys without mutating input", () => {
  const input = deepFreeze({
    prompt: "hello",
    mask_feather: 8,
    nested: {
      keep: 1,
      drop: 2,
    },
  });
  const pruned = pruneHiddenValues(input, ["mask_feather", "nested.drop"]);
  assert.deepEqual(pruned, {
    prompt: "hello",
    nested: { keep: 1 },
  });
  assert.equal(input.mask_feather, 8);
});

test("reusedRunSettings takes no name of an environment variable from a saved run", () => {
  const envVar = { type: "string", "x-komadirector": "env-var" };
  const service = { type: "object", properties: { token_env: envVar, region: { type: "string" } } };
  const normalized = normalizeSettingsSchema(
    {
      type: "object",
      properties: {
        steps: { type: "integer" },
        api_key_env: envVar,
        other_key_env: { anyOf: [envVar, { type: "null" }], default: null },
        service,
        services: { type: "array", items: service },
        gated: { type: "integer", "x-komadirector": { capability: "mask" } },
      },
    },
    [],
  );
  const saved = deepFreeze({
    steps: 30,
    api_key_env: "SAVED_A",
    other_key_env: "SAVED_B",
    service: { token_env: "SAVED_C", region: "x" },
    services: [{ token_env: "SAVED_D", region: "x" }],
    gated: 1,
  });
  const current = deepFreeze({
    steps: 20,
    api_key_env: "MINE",
    service: { token_env: "MINE_TOO", region: "y" },
    services: [],
    gated: 2,
  });
  assert.deepEqual(reusedRunSettings(saved, current, normalized), {
    steps: 30,
    api_key_env: "MINE",
    service: { token_env: "MINE_TOO", region: "y" },
    services: [],
  });
  // Nothing of the user's own: the setting is left out, and the plugin's default applies.
  assert.deepEqual(reusedRunSettings(saved, {}, normalized), { steps: 30 });
  assert.equal(saved.api_key_env, "SAVED_A");
});

test("shownSettings leaves out what the form does not show", () => {
  const envVar = { type: "string", "x-komadirector": "env-var" };
  const normalized = normalizeSettingsSchema(
    {
      type: "object",
      properties: {
        keyEnv: envVar,
        gated_env: { ...envVar, "x-komadirector": { kind: "env-var", capability: "mask" } },
        service: { type: "object", properties: { region: { type: "string" }, gated: { type: "string", "x-komadirector": { capability: "mask" } } } },
      },
    },
    [],
  );
  const values = deepFreeze({ keyEnv: "A", key_env: "B", gated_env: "C", service: { region: "x", gated: "D" } });
  assert.deepEqual(shownSettings(values, normalized), { keyEnv: "A", service: { region: "x" } });
  assert.deepEqual(shownSettings(values, normalizeSettingsSchema({ type: "object" }, [])), {});
});

describe("reusedRunSettings keeps the whole setting, wherever its schema has the mark", () => {
  const envVar = { type: "string", "x-komadirector": "env-var" };
  const string = { type: "string" };
  const forms: Record<string, Record<string, unknown>> = {
    "list[EnvVarName]": { type: "array", items: envVar },
    "list[list[EnvVarName]]": { type: "array", items: { type: "array", items: envVar } },
    "list of names or none": { anyOf: [{ type: "array", items: envVar }, { type: "null" }], default: null },
    "tuple[int, EnvVarName]": { type: "array", prefixItems: [{ type: "integer" }, envVar] },
    "tuple in the older form": { type: "array", items: [{ type: "integer" }, envVar] },
    "dict[str, EnvVarName]": { type: "object", additionalProperties: envVar },
    "dict[str, list[EnvVarName]]": { type: "object", additionalProperties: { type: "array", items: envVar } },
    "dict[EnvVarName, str]": { type: "object", propertyNames: envVar, additionalProperties: string },
    "dict with a key pattern": { type: "object", patternProperties: { "^x": envVar } },
    "EnvVarName | int": { anyOf: [envVar, { type: "integer" }] },
    "EnvVarName | int | None": { anyOf: [envVar, { type: "integer" }, { type: "null" }], default: null },
    "int | list[EnvVarName]": { anyOf: [{ type: "integer" }, { type: "array", items: envVar }] },
    "oneOf": { oneOf: [{ type: "integer" }, { type: "object", properties: { key: envVar } }] },
    "allOf": { allOf: [string, { "x-komadirector": { kind: "env-var" } }] },
    "a reference": { $ref: "#/$defs/Key" },
    "a list of references": { type: "array", items: { $ref: "#/$defs/Key" } },
    "a reference into a union": { $ref: "#/$defs/Either/anyOf/1" },
    "a model with a list": { $ref: "#/$defs/Service" },
    "a reference that leads nowhere": { type: "array", items: { $ref: "#/$defs/Missing" } },
    "a reference to another document": { type: "array", items: { $ref: "https://example.com/key.json" } },
  };
  const $defs = {
    Key: envVar,
    Either: { anyOf: [{ type: "integer" }, envVar] },
    Service: { type: "object", properties: { keys: { type: "array", items: { $ref: "#/$defs/Key" } } } },
  };
  for (const [form, schema] of Object.entries(forms)) {
    test(form, () => {
      const normalized = normalizeSettingsSchema(
        deepFreeze({ type: "object", $defs, properties: { steps: { type: "integer" }, auth: schema } }),
        [],
      );
      const saved = { steps: 30, auth: "FROM_THE_PROJECT" };
      assert.deepEqual(reusedRunSettings(saved, { steps: 20, auth: "MINE" }, normalized), { steps: 30, auth: "MINE" });
      assert.deepEqual(reusedRunSettings(saved, { steps: 20 }, normalized), { steps: 30 });
      assert.deepEqual(normalized.envVarSettings, ["auth"]);
    });
  }

  test("a saved setting the schema does not list is not taken when some setting holds a name", () => {
    // A setting with an alias: the plugin may also accept it by its other name, which no form shows.
    const properties = { steps: { type: "integer" }, apiKeyEnv: envVar };
    const saved = { steps: 30, api_key_env: "FROM_THE_PROJECT" };
    const normalized = normalizeSettingsSchema({ type: "object", properties }, []);
    assert.deepEqual(reusedRunSettings(saved, { apiKeyEnv: "MINE" }, normalized), { steps: 30, apiKeyEnv: "MINE" });
    const plain = normalizeSettingsSchema({ type: "object", properties: { steps: properties.steps } }, []);
    assert.deepEqual(reusedRunSettings({ steps: 30, other: 1 }, {}, plain), { steps: 30, other: 1 });
  });

  test("the mark as plain data, or as the name of a setting, is no mark", () => {
    const normalized = normalizeSettingsSchema(
      {
        type: "object",
        properties: {
          example: { type: "object", default: { "x-komadirector": "env-var" }, examples: [envVar] },
          model: { type: "object", properties: { "x-komadirector": { type: "string", default: "env-var" } } },
          hinted: { type: "string", "x-komadirector": { capability: "mask" } },
        },
      },
      ["mask"],
    );
    assert.deepEqual(normalized.envVarSettings, []);
  });
});

test("issuesToExtraErrors maps field, nested, array, and root errors into RJSF ErrorSchema", () => {
  assert.deepEqual(issuesToExtraErrors([]), {});

  const errorSchema = issuesToExtraErrors([
    { loc: [], message: "General failure", type: "value_error" },
    { loc: ["spread"], message: "Input should be <= 1", type: "less_than_equal" },
    { loc: ["spread"], message: "Extra note", type: "value_error" },
    { loc: ["sub", 0, "steps"], message: "Too small", type: "greater_than_equal" },
  ]);

  assert.deepEqual(errorSchema, {
    __errors: ["General failure"],
    spread: { __errors: ["Input should be <= 1", "Extra note"] },
    sub: {
      "0": {
        steps: { __errors: ["Too small"] },
      },
    },
  });
});
