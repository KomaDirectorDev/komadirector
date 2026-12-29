import assert from "node:assert/strict";
import { test } from "node:test";
import { type BridgeResult, type CommandHandlers, type Json, ShellError, type ShellBridge, createShell, dispatch } from "../src/index.ts";

const handlers = {
  "window.setTitle": ({ title }: { title: string }) => {
    if (title === "boom") throw new Error("kaboom");
    if (title === "nope") throw new ShellError("NotSupported", "no titles here");
    return null;
  },
} as unknown as CommandHandlers;

test("dispatch validates and maps errors", async () => {
  assert.deepEqual(await dispatch(handlers, "window.setTitle", { title: "ok" }), { ok: true, value: null });
  assert.equal(((await dispatch(handlers, "x", null)) as { error: { type: string } }).error.type, "UnknownCommand");
  assert.equal(((await dispatch(handlers, "window.setTitle", {})) as { error: { type: string } }).error.type, "InvalidArgs");
  assert.deepEqual(await dispatch(handlers, "window.setTitle", { title: "boom" }), { ok: false, error: { type: "Failed", message: "kaboom" } });
  assert.deepEqual(await dispatch(handlers, "window.setTitle", { title: "nope" }), {
    ok: false,
    error: { type: "NotSupported", message: "no titles here" },
  });
});

function bridgeReturning(result: BridgeResult, payload: Json = null): ShellBridge {
  return {
    kind: "mock",
    invoke: async () => result,
    listen: (_event, handler) => {
      handler(payload);
      return () => {};
    },
  };
}

test("createShell throws ShellError for errors and invalid results", async () => {
  const failing = createShell(bridgeReturning({ ok: false, error: { type: "NotSupported", message: "m" } }));
  await assert.rejects(failing.invoke("update.apply", { hasUnsavedChanges: false }), (e: unknown) => e instanceof ShellError && e.type === "NotSupported");
  const bogus = createShell(bridgeReturning({ ok: true, value: { name: 1 } }));
  await assert.rejects(bogus.invoke("app.info"), (e: unknown) => e instanceof ShellError && e.type === "Failed");
});

test("createShell drops event payloads that do not match the contract", () => {
  const seen: unknown[] = [];
  const original = console.error;
  console.error = () => {};
  try {
    createShell(bridgeReturning({ ok: true, value: null }, { paths: ["relative"] })).listen("file.drop", (p) => seen.push(p));
    createShell(bridgeReturning({ ok: true, value: null }, { paths: ["/abs"] })).listen("file.drop", (p) => seen.push(p));
  } finally {
    console.error = original;
  }
  assert.deepEqual(seen, [{ paths: ["/abs"] }]);
});
