/**
 * The JSON Schema validator behind the plugin settings forms.
 *
 * RJSF's own validator (`@rjsf/validator-ajv8`) compiles each schema into JavaScript with
 * `new Function`. The Electron UI runs under a Content-Security-Policy without `unsafe-eval`, where
 * ajv fails, and RJSF swallows that failure: `isValid` answers false for valid data, so a form with
 * `anyOf` / `oneOf` / `if` would quietly pick the wrong branch. `@cfworker/json-schema` interprets
 * schemas instead of compiling them, so it works under the CSP. The core still validates for real
 * (`/plugins/{id}/settings/validate`); this one serves the form.
 */
import { type OutputUnit, type Schema, Validator } from "@cfworker/json-schema";
import {
  type CustomValidator,
  type ErrorTransformer,
  type RJSFSchema,
  type RJSFValidationError,
  type UiSchema,
  type ValidationData,
  type ValidatorType,
  createErrorHandler,
  toErrorSchema,
  unwrapErrorHandler,
  validationDataMerge,
} from "@rjsf/utils";

/** Plugin settings schemas come from pydantic, which writes JSON Schema 2020-12. */
const DRAFT = "2020-12";
/** Sub-schemas RJSF validates on their own refer to the root's `$defs` as `#/...`; they get this base. */
const ROOT_ID = "urn:komadirector:settings-root";

/** Keywords that only report that a child failed; the child's own error says what is wrong. */
const WRAPPERS = new Set(["properties", "items", "prefixItems", "additionalProperties", "$ref", "allOf", "contains", "dependentSchemas"]);

type Json = Record<string, unknown>;

function isObject(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** `#/...` references rewritten to point into the root schema (the sub-schema has no `$defs`). */
function withRootRefs(node: unknown): unknown {
  if (Array.isArray(node)) return node.map(withRootRefs);
  if (!isObject(node)) return node;
  const out: Json = {};
  for (const [key, value] of Object.entries(node)) {
    out[key] = key === "$ref" && typeof value === "string" && value.startsWith("#") ? `${ROOT_ID}${value}` : withRootRefs(value);
  }
  return out;
}

const cache = new WeakMap<object, WeakMap<object, Validator>>();

function validatorFor(schema: RJSFSchema, rootSchema: RJSFSchema | undefined): Validator {
  const root = rootSchema ?? schema;
  let byRoot = cache.get(root);
  if (!byRoot) cache.set(root, (byRoot = new WeakMap()));
  let validator = byRoot.get(schema);
  if (!validator) {
    if (schema === root) {
      validator = new Validator(schema as Schema, DRAFT, false);
    } else {
      validator = new Validator(withRootRefs(schema) as Schema, DRAFT, false);
      validator.addSchema(root as Schema, ROOT_ID);
    }
    byRoot.set(schema, validator);
  }
  return validator;
}

/** `#/a/0/b` → `.a.0.b`, as RJSF names properties. */
function propertyOf(instanceLocation: string): string {
  const parts = instanceLocation.replace(/^#\/?/, "").split("/").filter(Boolean);
  return parts.map((p) => `.${decodeURIComponent(p).replace(/~1/g, "/").replace(/~0/g, "~")}`).join("");
}

/** cfworker's errors as RJSF's: leaf errors only, a missing property named as the property itself. */
export function toRjsfErrors(units: readonly OutputUnit[]): RJSFValidationError[] {
  const errors: RJSFValidationError[] = [];
  for (const unit of units) {
    if (WRAPPERS.has(unit.keyword)) continue;
    let property = propertyOf(unit.instanceLocation);
    let message = unit.error;
    const missing = unit.keyword === "required" ? /required property "(.*)"/.exec(unit.error)?.[1] : undefined;
    if (missing !== undefined) {
      property = `${property}.${missing}`;
      message = "is a required property";
    }
    errors.push({ name: unit.keyword, property, message, schemaPath: unit.keywordLocation, stack: `${property} ${message}`.trim() });
  }
  return errors;
}

export const settingsValidator: ValidatorType = {
  validateFormData(
    formData: unknown,
    schema: RJSFSchema,
    customValidate?: CustomValidator,
    transformErrors?: ErrorTransformer,
    uiSchema?: UiSchema,
  ): ValidationData<unknown> {
    let errors = toRjsfErrors(validatorFor(schema, undefined).validate(formData).errors);
    if (transformErrors) errors = transformErrors(errors, uiSchema);
    const data = { errors, errorSchema: toErrorSchema(errors) };
    if (!customValidate) return data;
    const custom = unwrapErrorHandler(customValidate(formData, createErrorHandler(formData), uiSchema));
    return validationDataMerge(data, custom);
  },

  isValid(schema: RJSFSchema, formData: unknown, rootSchema: RJSFSchema): boolean {
    return validatorFor(schema, rootSchema).validate(formData).valid;
  },

  rawValidation<Result = OutputUnit>(schema: RJSFSchema, formData?: unknown): { errors?: Result[]; validationError?: Error } {
    try {
      const result = validatorFor(schema, undefined).validate(formData);
      return { errors: result.errors as Result[] };
    } catch (e) {
      return { validationError: e instanceof Error ? e : new Error(String(e)) };
    }
  },
};
