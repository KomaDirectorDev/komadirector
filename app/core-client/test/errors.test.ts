/** Error bodies become CoreError (the core answers every error as `{"error": {type, message}}`). */
import assert from "node:assert/strict";
import { test } from "node:test";

import { CoreError } from "../src/index.ts";

test("the core's error body gives type, message and status", () => {
  const body = { error: { type: "RequestValidationError", message: "query.w: Input should be greater than 0" } };
  const e = CoreError.fromBody(422, body);
  assert.equal(e.type, "RequestValidationError");
  assert.equal(e.message, "query.w: Input should be greater than 0");
  assert.equal(e.status, 422);
  assert.equal(e.name, "CoreError");
});

test("framework errors use the same body", () => {
  const e = CoreError.fromBody(401, { error: { type: "UnauthorizedError", message: "missing or wrong token" } });
  assert.equal(e.type, "UnauthorizedError");
  assert.equal(e.message, "missing or wrong token");
});

test("a missing message is empty", () => {
  assert.equal(CoreError.fromBody(500, { error: { type: "InternalServerError" } }).message, "");
});

test("any other body is an HTTPError with the status", () => {
  for (const body of [undefined, null, "Internal Server Error", [], { detail: "Not Found" }, { error: "x" }]) {
    const e = CoreError.fromBody(404, body);
    assert.equal(e.type, "HTTPError");
    assert.equal(e.message, "HTTP 404");
    assert.equal(e.status, 404);
  }
});
