// The settings forms' JSON Schema validator. This file runs with code generation from strings
// disallowed (package.json), as the Electron UI's Content-Security-Policy does.
import { createSchemaUtils, type RJSFSchema } from "@rjsf/utils";
import assert from "node:assert/strict";
import { test } from "node:test";
import { settingsValidator as validator } from "../../src/plugins/validator.ts";

test("eval is really off in this test run", () => {
  assert.throws(() => new Function("return 1"), EvalError);
});

const settings: RJSFSchema = {
  type: "object",
  $defs: { Sampler: { type: "string", enum: ["euler", "ddim"] } },
  properties: {
    steps: { type: "integer", minimum: 1, maximum: 50 },
    sampler: { $ref: "#/$defs/Sampler" },
    size: {
      oneOf: [
        { title: "Preset", type: "string", enum: ["small", "large"] },
        { title: "Custom", type: "object", properties: { width: { type: "integer" } }, required: ["width"] },
      ],
    },
  },
  required: ["steps"],
};

test("valid data has no errors", () => {
  assert.deepEqual(validator.validateFormData({ steps: 20, sampler: "ddim", size: "small" }, settings), { errors: [], errorSchema: {} });
});

test("errors name the property, as RJSF expects", () => {
  const { errors, errorSchema } = validator.validateFormData({ steps: 0, sampler: "plms" }, settings);
  assert.deepEqual(errors.map((e) => [e.name, e.property]).sort(), [["enum", ".sampler"], ["minimum", ".steps"]]);
  assert.ok(errorSchema.steps?.__errors?.length);
  assert.ok(errorSchema.sampler?.__errors?.length);
  const missing = validator.validateFormData({}, settings).errors;
  assert.deepEqual(missing.map((e) => [e.name, e.property, e.message]), [["required", ".steps", "is a required property"]]);
});

test("sub-schemas resolve references against the root schema", () => {
  assert.equal(validator.isValid({ $ref: "#/$defs/Sampler" }, "euler", settings), true);
  assert.equal(validator.isValid({ $ref: "#/$defs/Sampler" }, "plms", settings), false);
});

test("RJSF picks the matching oneOf branch (the check ajv cannot do without eval)", () => {
  const utils = createSchemaUtils(validator, settings);
  const options = (settings.properties!.size as RJSFSchema).oneOf as RJSFSchema[];
  assert.equal(utils.getClosestMatchingOption({ width: 300 }, options, 0), 1);
  assert.equal(utils.getClosestMatchingOption("large", options, 1), 0);
});

test("custom validation and error transforms are applied", () => {
  const result = validator.validateFormData(
    { steps: 60 },
    settings,
    (data, errors) => {
      errors.addError("root problem");
      return errors;
    },
    (errors) => errors.map((e) => ({ ...e, message: `!${e.message}` })),
  );
  assert.match(result.errors.find((e) => e.property === ".steps")!.message!, /^!/);
  assert.deepEqual(result.errorSchema.__errors, ["root problem"]);
});

test("rawValidation returns cfworker's errors", () => {
  const raw = validator.rawValidation<{ keyword: string }>(settings, { steps: "x" });
  assert.ok(raw.errors?.some((e) => e.keyword === "type"));
});
