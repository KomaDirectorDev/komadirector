import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { unrouteAndWait } from "./route-cleanup.ts";

describe("unrouteAndWait", () => {
  test("releases held requests, installs the guard while waiting, then unroutes only the guard", async () => {
    const order: string[] = [];
    let guardUrl = "";
    let finishFirstUnroute!: () => void;
    const firstUnrouteDone = new Promise<void>((resolve) => {
      finishFirstUnroute = resolve;
    });
    const target = {
      isClosed: () => false,
      unrouteAll: async (options?: { behavior?: "default" | "ignoreErrors" | "wait" }) => {
        order.push(`unrouteAll-start:${options?.behavior ?? "none"}`);
        await firstUnrouteDone;
        order.push("unrouteAll-end");
      },
      route: async (url: string) => {
        guardUrl = url;
        order.push("guard-route-start");
        finishFirstUnroute();
        order.push("guard-route-end");
      },
      unroute: async (url: string) => {
        order.push(`unroute:${url === guardUrl ? "guard" : url}`);
      },
    };
    await unrouteAndWait(target, [() => order.push("release-1"), () => order.push("release-2")]);
    assert.deepEqual(order, [
      "release-1",
      "release-2",
      "unrouteAll-start:wait",
      "guard-route-start",
      "guard-route-end",
      "unrouteAll-end",
      "unroute:guard",
    ]);
  });

  test("a timed-out cleanup that finishes later removes only the guard, keeping routes added since", async () => {
    const activeRoutes = new Set<string>(["**/old"]);
    let finishOldUnroute!: () => void;
    const oldUnrouteDone = new Promise<void>((resolve) => {
      finishOldUnroute = resolve;
    });
    const target = {
      isClosed: () => false,
      unrouteAll: async () => {
        activeRoutes.clear();
        await oldUnrouteDone;
      },
      route: async (url: string) => {
        activeRoutes.add(url);
      },
      unroute: async (url: string) => {
        activeRoutes.delete(url);
      },
    };
    const origWarn = console.warn;
    console.warn = () => {};
    try {
      await unrouteAndWait(target, undefined, 25);
      // After unrouteAndWait timed out and returned, the test registers a new route.
      await target.route("**/new-route");
      assert.ok(activeRoutes.has("**/new-route"));
      // Now the hung handler finally ends and the earlier cleanup resumes.
      finishOldUnroute();
      await new Promise<void>((resolve) => setTimeout(resolve, 20));
    } finally {
      console.warn = origWarn;
    }
    assert.equal(activeRoutes.has("**/new-route"), true, "late cleanup must not remove routes added after timeout");
    assert.equal(activeRoutes.size, 1, "only the newly added route should remain (guard removed)");
  });

  test("preserves a failing test error when release or unrouteAll throws", async () => {
    const target = {
      isClosed: () => false,
      unrouteAll: async () => {
        throw new Error("cleanup boom");
      },
      route: async () => {},
      unroute: async () => {},
    };
    await assert.rejects(async () => {
      try {
        throw new Error("real test failure");
      } finally {
        await unrouteAndWait(target, () => {
          throw new Error("release boom");
        });
      }
    }, /real test failure/);
  });

  test("bounds waiting when unrouteAll hangs and logs the caller stack", async () => {
    let release!: () => void;
    const neverSettles = new Promise<void>((resolve) => {
      release = resolve;
    });
    const target = {
      isClosed: () => false,
      unrouteAll: () => neverSettles,
      route: async () => {},
      unroute: async () => {},
    };
    const warnings: string[] = [];
    const origWarn = console.warn;
    console.warn = (...args: unknown[]) => {
      warnings.push(args.map(String).join(" "));
    };
    try {
      const started = Date.now();
      await unrouteAndWait(target, undefined, 50);
      const elapsed = Date.now() - started;
      assert.ok(elapsed < 2_000, `expected bounded wait, took ${elapsed} ms`);
    } finally {
      console.warn = origWarn;
      release();
    }
    assert.equal(warnings.length, 1);
    assert.match(warnings[0]!, /unrouteAll timed out after 50 ms/);
    assert.match(warnings[0]!, /route-cleanup\.test\.ts/);
  });

  test("skips unrouteAll when the page is already closed", async () => {
    let called = false;
    let released = false;
    const target = {
      isClosed: () => true,
      unrouteAll: async () => {
        called = true;
      },
      route: async () => {
        called = true;
      },
      unroute: async () => {
        called = true;
      },
    };
    await unrouteAndWait(target, () => {
      released = true;
    });
    assert.equal(released, true);
    assert.equal(called, false);
  });
});
