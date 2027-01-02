import type { ErrorSchema, RJSFSchema, UiSchema } from "@rjsf/utils";

type JsonObject = Record<string, unknown>;

export interface SettingsIssue {
  loc: readonly (string | number)[];
  message: string;
  type: string;
}

/** A plugin's settings schema as the form uses it, and which of its settings need special care. */
export interface NormalizedSettingsSchema {
  schema: RJSFSchema;
  uiSchema: UiSchema;
  hiddenFields: string[];
  /** Dotted paths of the single fields that hold the name of an environment variable. */
  envVarFields: string[];
  /**
   * The top-level settings that are or contain the name of an environment variable: also in a list, a map
   * or a union, and where a reference cannot be followed.
   */
  envVarSettings: string[];
  /** Whether a saved setting that is not one of the schema's may hold such a name. */
  unlistedMayNameEnvVar: boolean;
}

interface NormalizeContext {
  root: JsonObject;
  capabilities: ReadonlySet<string>;
  uiSchema: UiSchema;
  hiddenFields: string[];
  envVarFields: string[];
}

const ENV_VAR_PLACEHOLDER = "ENV_VAR_NAME";
const ENV_VAR_HELP = "Enter an environment variable name only (never the secret itself).";
const FORBIDDEN_KEYS = new Set(["__proto__", "constructor", "prototype"]);

function isPlainObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function cloneValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(cloneValue);
  if (isPlainObject(value)) {
    const out: JsonObject = {};
    for (const [key, entry] of Object.entries(value)) {
      if (!FORBIDDEN_KEYS.has(key)) out[key] = cloneValue(entry);
    }
    return out;
  }
  return value;
}

function cloneObject(obj: JsonObject): JsonObject {
  return cloneValue(obj) as JsonObject;
}

/** Whether a plugin declares a given capability. */
export function hasCapability(plugin: { capabilities: readonly string[] }, capability: string): boolean {
  return plugin.capabilities.includes(capability);
}

function decodePointerSegment(segment: string): string {
  return segment.replace(/~1/g, "/").replace(/~0/g, "~");
}

function resolveJsonPointer(root: JsonObject, ref: string): JsonObject | null {
  if (!ref.startsWith("#/")) return null;
  const parts = ref.slice(2).split("/").map(decodePointerSegment);
  let cursor: unknown = root;
  for (const part of parts) {
    if (!isPlainObject(cursor) || !Object.hasOwn(cursor, part)) return null;
    cursor = cursor[part];
  }
  return isPlainObject(cursor) ? cursor : null;
}

function mergeKomaDirectorExtension(baseVal: unknown, outerVal: unknown): unknown {
  if (baseVal === undefined) return outerVal;
  if (outerVal === undefined) return baseVal;
  if (baseVal === "env-var" && isPlainObject(outerVal)) return { ...outerVal, kind: "env-var" };
  if (outerVal === "env-var" && isPlainObject(baseVal)) return { ...baseVal, kind: "env-var" };
  if (isPlainObject(baseVal) && isPlainObject(outerVal)) return { ...baseVal, ...outerVal };
  return outerVal;
}

function mergeSchemas(base: JsonObject, overlay: JsonObject): JsonObject {
  const merged: JsonObject = { ...base };
  for (const [key, value] of Object.entries(overlay)) {
    if (key === "x-komadirector") {
      merged[key] = mergeKomaDirectorExtension(base[key], value);
    } else {
      merged[key] = value;
    }
  }
  return merged;
}

function isNullSchema(branch: unknown): boolean {
  return (
    isPlainObject(branch) &&
    branch.type === "null" &&
    !branch.properties &&
    !branch.enum &&
    !branch.anyOf &&
    !branch.oneOf
  );
}

function stripUnsupportedMetaSchema(node: JsonObject): void {
  if (typeof node.$schema === "string" && node.$schema.includes("2020-12")) {
    delete node.$schema;
  }
}

interface UnwrapResult {
  node: JsonObject;
  wasNullable: boolean;
}

/** Resolves `$ref`, single-item `allOf` wrappers, and Pydantic nullable `anyOf` unions on a node. */
function unwrapNode(raw: JsonObject, root: JsonObject, visiting: ReadonlySet<string>): UnwrapResult {
  let node = raw;
  let wasNullable = false;

  for (;;) {
    stripUnsupportedMetaSchema(node);

    if (typeof node.$ref === "string" && node.$ref.startsWith("#/") && !visiting.has(node.$ref)) {
      const target = resolveJsonPointer(root, node.$ref);
      if (target) {
        const nextVisiting = new Set(visiting);
        nextVisiting.add(node.$ref);
        const resolvedTarget = unwrapNode(cloneObject(target), root, nextVisiting);
        wasNullable = wasNullable || resolvedTarget.wasNullable;
        const overlay: JsonObject = {};
        for (const [key, val] of Object.entries(node)) {
          if (key !== "$ref") overlay[key] = val;
        }
        node = mergeSchemas(resolvedTarget.node, overlay);
        continue;
      }
    }

    if (Array.isArray(node.allOf) && node.allOf.length === 1 && isPlainObject(node.allOf[0]) && !node.properties && !node.type) {
      const resolvedInner = unwrapNode(node.allOf[0], root, visiting);
      wasNullable = wasNullable || resolvedInner.wasNullable;
      const overlay: JsonObject = {};
      for (const [key, val] of Object.entries(node)) {
        if (key !== "allOf") overlay[key] = val;
      }
      node = mergeSchemas(resolvedInner.node, overlay);
      continue;
    }

    if (Array.isArray(node.anyOf) && node.anyOf.length === 2) {
      const [first, second] = node.anyOf;
      const nonNull = isNullSchema(first) && !isNullSchema(second) ? second : isNullSchema(second) && !isNullSchema(first) ? first : null;
      if (isPlainObject(nonNull)) {
        const resolvedSub = unwrapNode(nonNull, root, visiting);
        wasNullable = true;
        const overlay: JsonObject = {};
        for (const [key, val] of Object.entries(node)) {
          if (key === "anyOf") continue;
          if (key === "default" && val === null) continue;
          overlay[key] = val;
        }
        node = mergeSchemas(resolvedSub.node, overlay);
        continue;
      }
    }

    break;
  }

  return { node, wasNullable };
}

function getRequiredCapability(prop: JsonObject): string | null {
  const ext = prop["x-komadirector"];
  if (isPlainObject(ext)) {
    if (typeof ext.capability === "string" && ext.capability.length > 0) return ext.capability;
    if (typeof ext.requiresCapability === "string" && ext.requiresCapability.length > 0) return ext.requiresCapability;
  }
  const flat = prop["x-komadirector-capability"];
  if (typeof flat === "string" && flat.length > 0) return flat;
  return null;
}

function isEnvVarField(prop: JsonObject): boolean {
  const ext = prop["x-komadirector"];
  return ext === "env-var" || (isPlainObject(ext) && ext.kind === "env-var");
}

/** Keywords whose value is data, not a schema. */
const DATA_KEYWORDS = new Set(["default", "enum", "const", "examples", "required", "x-komadirector"]);
/** Keywords whose value is a map from names to schemas: the names mean nothing here. */
const SCHEMA_MAPS = new Set(["properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"]);

/**
 * Whether a value under `schema` may be the name of an environment variable: some schema reachable from it
 * has the mark, or cannot be followed (the core reads it in the same way, `env_var_settings`).
 */
function mayNameEnvVar(schema: unknown, root: JsonObject): boolean {
  const seen = new Set<JsonObject>();
  const open: unknown[] = [schema];
  while (open.length > 0) {
    const node = open.pop();
    if (Array.isArray(node)) {
      open.push(...(node as unknown[]));
      continue;
    }
    if (!isPlainObject(node) || seen.has(node)) continue;
    seen.add(node);
    if (isEnvVarField(node) || "$dynamicRef" in node || "$recursiveRef" in node || (node !== root && "$id" in node)) return true;
    for (const [key, value] of Object.entries(node)) {
      if (key === "$ref") {
        const target = value === "#" ? root : typeof value === "string" ? resolveJsonPointer(root, value) : null;
        if (target === null) return true;
        open.push(target);
      } else if (SCHEMA_MAPS.has(key)) {
        if (isPlainObject(value)) open.push(...Object.values(value));
      } else if (!DATA_KEYWORDS.has(key)) {
        open.push(value);
      }
    }
  }
  return false;
}

function setNestedUiSchema(rootUi: UiSchema, path: readonly string[], entry: UiSchema): void {
  let cursor: Record<string, unknown> = rootUi;
  for (let i = 0; i < path.length - 1; i++) {
    const segment = path[i]!;
    if (!isPlainObject(cursor[segment])) cursor[segment] = {};
    cursor = cursor[segment] as Record<string, unknown>;
  }
  const leaf = path[path.length - 1];
  if (leaf) {
    const existing = isPlainObject(cursor[leaf]) ? cursor[leaf] : {};
    cursor[leaf] = { ...existing, ...entry };
  }
}

function normalizeSchemaNode(
  rawNode: JsonObject,
  ctx: NormalizeContext,
  visiting: ReadonlySet<string>,
  pathSegments: readonly string[],
): JsonObject {
  const { node } = unwrapNode(rawNode, ctx.root, visiting);

  if (isPlainObject(node.properties)) {
    const nextProps: JsonObject = {};
    const droppedFromRequired = new Set<string>();

    for (const [key, rawProp] of Object.entries(node.properties)) {
      if (!isPlainObject(rawProp)) {
        nextProps[key] = rawProp;
        continue;
      }
      const nextPath = [...pathSegments, key];
      const fieldPath = nextPath.join(".");
      const unwrapped = unwrapNode(rawProp, ctx.root, visiting);
      if (unwrapped.wasNullable) droppedFromRequired.add(key);

      const requiredCapability = getRequiredCapability(unwrapped.node);
      if (requiredCapability !== null && !ctx.capabilities.has(requiredCapability)) {
        ctx.hiddenFields.push(fieldPath);
        droppedFromRequired.add(key);
        continue;
      }

      const normalizedProp = normalizeSchemaNode(unwrapped.node, ctx, visiting, nextPath);
      if (isEnvVarField(normalizedProp)) {
        ctx.envVarFields.push(fieldPath);
        setNestedUiSchema(ctx.uiSchema, nextPath, {
          "ui:placeholder": ENV_VAR_PLACEHOLDER,
          "ui:help": ENV_VAR_HELP,
        });
      }
      nextProps[key] = normalizedProp;
    }

    node.properties = nextProps;
    if (Array.isArray(node.required)) {
      const filtered = node.required.filter((item): item is string => typeof item === "string" && !droppedFromRequired.has(item));
      if (filtered.length > 0) node.required = filtered;
      else delete node.required;
    }
  }

  if (isPlainObject(node.items)) {
    node.items = normalizeSchemaNode(node.items, ctx, visiting, pathSegments);
  }
  if (Array.isArray(node.prefixItems)) {
    node.prefixItems = node.prefixItems.map((item) => (isPlainObject(item) ? normalizeSchemaNode(item, ctx, visiting, pathSegments) : item));
  }
  if (isPlainObject(node.additionalProperties)) {
    node.additionalProperties = normalizeSchemaNode(node.additionalProperties, ctx, visiting, pathSegments);
  }
  for (const combinator of ["anyOf", "oneOf", "allOf"] as const) {
    const branches = node[combinator];
    if (Array.isArray(branches)) {
      node[combinator] = branches.map((branch) => (isPlainObject(branch) ? normalizeSchemaNode(branch, ctx, visiting, pathSegments) : branch));
    }
  }

  return node;
}

function hasLocalDefinitionRefs(value: unknown, isRoot = false): boolean {
  if (Array.isArray(value)) return value.some((item) => hasLocalDefinitionRefs(item));
  if (!isPlainObject(value)) return false;
  if (typeof value.$ref === "string" && (value.$ref.startsWith("#/$defs/") || value.$ref.startsWith("#/definitions/"))) {
    return true;
  }
  for (const [key, entry] of Object.entries(value)) {
    if (isRoot && (key === "$defs" || key === "definitions")) continue;
    if (hasLocalDefinitionRefs(entry)) return true;
  }
  return false;
}

/**
 * Normalizes a plugin settings JSON Schema for `@rjsf/core` (validated by `validator.ts`):
 * clones without mutating, strips Draft 2020-12 `$schema`, resolves `$defs`, unwraps Pydantic
 * nullable unions, hides fields gated on missing capabilities, and annotates `env-var` fields.
 * The root `title` and `description` are dropped: Pydantic fills them with the settings class name
 * and its docstring, which are for developers, and the form already sits under the plugin's name.
 */
export function normalizeSettingsSchema(
  rawSchema: Record<string, unknown>,
  capabilities: readonly string[],
): NormalizedSettingsSchema {
  const cloned = cloneObject(rawSchema);
  const ctx: NormalizeContext = {
    root: cloned,
    capabilities: new Set(capabilities),
    uiSchema: {},
    hiddenFields: [],
    envVarFields: [],
  };
  // Before the form's own changes: they edit the schema in place and leave parts of it out.
  const { properties } = unwrapNode(cloneObject(cloned), cloned, new Set()).node;
  const envVarSettings = Object.entries(isPlainObject(properties) ? properties : {})
    .filter(([, property]) => mayNameEnvVar(property, cloned))
    .map(([name]) => name);
  const unlistedMayNameEnvVar = mayNameEnvVar(cloned, cloned);
  const schema = normalizeSchemaNode(cloned, ctx, new Set(), []);
  delete schema.title;
  delete schema.description;
  if (!hasLocalDefinitionRefs(schema, true)) {
    delete schema.$defs;
    delete schema.definitions;
  }
  return {
    schema: schema as RJSFSchema,
    uiSchema: ctx.uiSchema,
    hiddenFields: ctx.hiddenFields,
    envVarFields: ctx.envVarFields,
    envVarSettings,
    unlistedMayNameEnvVar,
  };
}

function pruneObject(
  values: JsonObject,
  hiddenSet: ReadonlySet<string>,
  prefix: string,
): JsonObject {
  const out: JsonObject = {};
  for (const [key, val] of Object.entries(values)) {
    if (FORBIDDEN_KEYS.has(key)) continue;
    const fieldPath = prefix ? `${prefix}.${key}` : key;
    if (hiddenSet.has(fieldPath)) continue;
    if (isPlainObject(val)) {
      out[key] = pruneObject(val, hiddenSet, fieldPath);
    } else {
      out[key] = cloneValue(val);
    }
  }
  return out;
}

/** Returns a cloned copy of `values` with all `hiddenFields` removed. */
export function pruneHiddenValues(
  values: Record<string, unknown>,
  hiddenFields: readonly string[],
): Record<string, unknown> {
  return pruneObject(values, new Set(hiddenFields), "");
}

/**
 * The settings of a saved run for the settings form, without the names of environment variables.
 *
 * A run is saved in the project, which may come from someone else. The name decides which value is sent to
 * the plugin's service, so a setting that is or contains one keeps the user's `current` value. So does a
 * setting that the schema does not list, when the plugin has such names: the form would not show it.
 */
export function reusedRunSettings(
  saved: Record<string, unknown>,
  current: Record<string, unknown>,
  normalized: Pick<NormalizedSettingsSchema, "schema" | "hiddenFields" | "envVarSettings" | "unlistedMayNameEnvVar">,
): Record<string, unknown> {
  const listed = normalized.schema.properties ?? {};
  // Whole top-level settings: a name inside a list or a map has no path of its own in the saved values.
  const own = (key: string) =>
    normalized.envVarSettings.includes(key) ||
    (normalized.unlistedMayNameEnvVar && !Object.hasOwn(listed, key) && !normalized.hiddenFields.includes(key));
  const pick = (values: Record<string, unknown>, mine: boolean) =>
    Object.fromEntries(Object.entries(values).filter(([key]) => own(key) === mine));
  return pruneHiddenValues({ ...pick(saved, false), ...pick(current, true) }, normalized.hiddenFields);
}

/**
 * What the settings form shows of `values`: no hidden fields, and no setting the schema does not list. Saving a
 * step sends only this, so the user allows no name of an environment variable that they could not see.
 */
export function shownSettings(
  values: Record<string, unknown>,
  { schema, hiddenFields }: Pick<NormalizedSettingsSchema, "schema" | "hiddenFields">,
): Record<string, unknown> {
  const listed = Object.entries(values).filter(([key]) => Object.hasOwn(schema.properties ?? {}, key));
  return pruneHiddenValues(Object.fromEntries(listed), hiddenFields);
}

/** Maps core/Pydantic validation issues into an RJSF `ErrorSchema` tree. */
export function issuesToExtraErrors(issues: readonly SettingsIssue[]): ErrorSchema {
  const root: JsonObject = {};
  for (const issue of issues) {
    let cursor = root;
    for (const part of issue.loc) {
      const key = String(part);
      if (FORBIDDEN_KEYS.has(key)) continue;
      if (!isPlainObject(cursor[key])) {
        cursor[key] = {};
      }
      cursor = cursor[key] as JsonObject;
    }
    const existing = Array.isArray(cursor.__errors) ? (cursor.__errors as string[]) : [];
    existing.push(issue.message);
    cursor.__errors = existing;
  }
  return root as ErrorSchema;
}
