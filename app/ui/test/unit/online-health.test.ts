import assert from "node:assert/strict";
import { describe, test } from "node:test";
import type { Plugin, PluginsView } from "../../src/plugins/model.ts";
import { createOnlineHealthController, unavailablePluginIds } from "../../src/plugins/onlineHealth.ts";

function makePlugin(overrides: Partial<Plugin> & Pick<Plugin, "id">): Plugin {
  return {
    version: "0.1.0",
    role: "generate",
    capabilities: [],
    source: "folder",
    origin: "test",
    settingsSchema: { type: "object", properties: {} },
    defaultSettings: {},
    runner: "in_process",
    resource: "gpu",
    loaded: null,
    credentials: [],
    unavailableReason: null,
    motionLimits: null,
    modelLicence: { status: "unknown", name: null, url: null, notes: null },
    workflowEditable: false,
    overridesBase: false,
    projectTrusted: null,
    workflowWritable: false,
    workflowWriteFenced: false,
    ...overrides,
  };
}

function makeView(plugins: Plugin[]): PluginsView {
  return {
    contractVersion: "2",
    knownCapabilities: [],
    plugins,
    problems: [],
  };
}

interface FakeClock {
  setTimer: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  clearTimer: (id: ReturnType<typeof setTimeout>) => void;
  advance: (ms: number) => void;
  pendingCount: () => number;
}

function createFakeClock(start = 10_000): FakeClock {
  let time = start;
  let nextId = 1;
  const timers = new Map<number, { at: number; fn: () => void }>();
  return {
    setTimer(fn, ms) {
      const id = nextId++;
      timers.set(id, { at: time + ms, fn });
      return id as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimer(id) {
      timers.delete(id as unknown as number);
    },
    advance(ms) {
      const target = time + ms;
      for (;;) {
        let earliest: [number, { at: number; fn: () => void }] | null = null;
        for (const entry of timers.entries()) {
          if (entry[1].at <= target && (!earliest || entry[1].at < earliest[1].at)) {
            earliest = entry;
          }
        }
        if (!earliest) break;
        const [id, item] = earliest;
        timers.delete(id);
        time = item.at;
        item.fn();
      }
      time = target;
    },
    pendingCount: () => timers.size,
  };
}

const flushMicrotasks = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

describe("unavailablePluginIds", () => {
  test("selects every unavailable trusted plugin regardless of runner, excluding healthy and untrusted ones", () => {
    const view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
      makePlugin({ id: "generate.fake-blend", runner: "in_process", unavailableReason: null }),
      makePlugin({ id: "generate.process-offline", runner: "process", unavailableReason: "crashed" }),
      makePlugin({ id: "generate.remote-offline", runner: "remote", unavailableReason: "cannot reach host" }),
      makePlugin({ id: "generate.remote-ready", runner: "remote", unavailableReason: null }),
      makePlugin({ id: "generate.project-untrusted", runner: "in_process", unavailableReason: "offline", projectTrusted: false }),
      makePlugin({ id: "generate.project-trusted", runner: "in_process", unavailableReason: "timeout", projectTrusted: true }),
    ]);
    assert.deepEqual(unavailablePluginIds(view), [
      "generate.comfyui-t2i",
      "generate.process-offline",
      "generate.remote-offline",
      "generate.project-trusted",
    ]);
    assert.deepEqual(unavailablePluginIds(undefined), []);
  });
});

describe("createOnlineHealthController", () => {
  test("coalesces multiple online events in a short time into one check and checks again on a later online event", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    let settled = 0;
    const view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
      makePlugin({ id: "generate.fake-blend", runner: "in_process", unavailableReason: null }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: async (id) => {
        checked.push(id);
        return { status: "unavailable", message: "still down" };
      },
      onSettled: () => {
        settled += 1;
      },
      debounceMs: 200,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    // Three rapid online events within 200ms coalesce into one check.
    controller.onOnline();
    clock.advance(50);
    controller.onOnline();
    clock.advance(50);
    controller.onOnline();
    assert.deepEqual(checked, []);

    clock.advance(200);
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);
    assert.equal(settled, 1);

    // No 1500ms cooldown: a later online event after the first check finishes is not dropped.
    clock.advance(300);
    controller.onOnline();
    clock.advance(200);
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.comfyui-t2i", "generate.comfyui-t2i"]);
    assert.equal(settled, 2);
  });

  test("schedules at most one follow-up when online arrives during an in-flight check that finishes still unavailable (B1)", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    const resolvers: Array<(value: { status: string; message: string }) => void> = [];
    let settled = 0;
    const view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: (id) => {
        checked.push(id);
        return new Promise((resolve) => resolvers.push(resolve));
      },
      onSettled: () => {
        settled += 1;
      },
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    // First check starts into a still-dead network.
    controller.onOnline();
    clock.advance(100);
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);
    assert.equal(controller.isRunning(), true);

    // Multiple online bursts arrive while the first check is in flight: never doubled, queued for 1 follow-up.
    controller.onOnline();
    clock.advance(100);
    controller.onOnline();
    clock.advance(100);
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);
    assert.equal(settled, 0);

    // First check finishes unavailable: exactly one follow-up starts immediately.
    resolvers[0]!({ status: "unavailable", message: "dead network" });
    await flushMicrotasks();
    assert.equal(settled, 1);
    assert.deepEqual(checked, ["generate.comfyui-t2i", "generate.comfyui-t2i"]);
    assert.equal(controller.isRunning(), true);

    // Follow-up finishes unavailable too: no further retries/polling.
    resolvers[1]!({ status: "unavailable", message: "still down" });
    await flushMicrotasks();
    assert.equal(settled, 2);
    assert.equal(controller.isRunning(), false);
    assert.deepEqual(checked, ["generate.comfyui-t2i", "generate.comfyui-t2i"]);
  });

  test("skips follow-up when the in-flight check already succeeded or offline arrived before it finished (B1)", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    const resolvers: Array<(value: { status: string; message: string }) => void> = [];
    const view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: (id) => {
        checked.push(id);
        return new Promise((resolve) => resolvers.push(resolve));
      },
      onSettled: () => undefined,
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    // Case 1: in-flight check succeeds -> no follow-up needed.
    controller.onOnline();
    clock.advance(100);
    controller.onOnline();
    clock.advance(100);
    resolvers[0]!({ status: "ok", message: "" });
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);

    // Case 2: offline arrives while in-flight -> clears follow-up.
    controller.onOnline();
    clock.advance(100);
    controller.onOnline();
    clock.advance(100);
    controller.onOffline();
    resolvers[1]!({ status: "unavailable", message: "offline" });
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.comfyui-t2i", "generate.comfyui-t2i"]);
  });

  test("waits once for the plugin list if online fires before plugins are loaded (C1)", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    let view: PluginsView | undefined = undefined;

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: async (id) => {
        checked.push(id);
        return { status: "ok", message: "" };
      },
      onSettled: () => undefined,
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    controller.onOnline();
    clock.advance(100);
    assert.deepEqual(checked, []);

    view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
    ]);
    controller.onPluginsLoaded();
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);

    // Subsequent onPluginsLoaded calls do not re-trigger without another online event.
    controller.onPluginsLoaded();
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);
  });

  test("online while plugin list is refetching checks newly offline plugins once when the read succeeds (B1)", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    let fetching = true;
    // Stale cached list still shows ComfyUI as ready while the post-failure GET /plugins is in flight.
    let view: PluginsView = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: null }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      isPluginsFetching: () => fetching,
      checkHealth: async (id) => {
        checked.push(id);
        return { status: "ok", message: "" };
      },
      onSettled: () => undefined,
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    // Network returns during the slow GET /plugins probe: cached list says ready, so nobody is asked yet.
    controller.onOnline();
    clock.advance(100);
    await flushMicrotasks();
    assert.deepEqual(checked, []);

    // If that read fails, the mark stays until the next successful read (onPluginsLoaded is only called on success).
    // Now the read succeeds with ComfyUI marked offline: controller checks it once.
    fetching = false;
    view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
    ]);
    controller.onPluginsLoaded();
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);
  });

  test("online while plugin list is refetching does not double-check a plugin already asked by the same event (B1)", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    let fetching = true;
    // A is already offline in cache; B is still ready until the in-flight GET /plugins finishes.
    let view: PluginsView = makeView([
      makePlugin({ id: "generate.already-offline", runner: "in_process", unavailableReason: "offline" }),
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: null }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      isPluginsFetching: () => fetching,
      checkHealth: async (id) => {
        checked.push(id);
        return { status: "unavailable", message: "still offline" };
      },
      onSettled: () => undefined,
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    // A is checked immediately and answers while GET /plugins is still in flight.
    controller.onOnline();
    clock.advance(100);
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.already-offline"]);

    // Now the in-flight GET /plugins finishes with both A and B offline: only B is checked (A was already asked by this event).
    fetching = false;
    view = makeView([
      makePlugin({ id: "generate.already-offline", runner: "in_process", unavailableReason: "offline" }),
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
    ]);
    controller.onPluginsLoaded();
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.already-offline", "generate.comfyui-t2i"]);
  });

  test("no loop when onSettled triggers a plugin-list refetch that returns an unchanged list (B1)", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    let settled = 0;
    const view: PluginsView = makeView([
      makePlugin({ id: "generate.already-offline", runner: "in_process", unavailableReason: "offline" }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      isPluginsFetching: () => false,
      checkHealth: async (id) => {
        checked.push(id);
        return { status: "unavailable", message: "still offline" };
      },
      onSettled: () => {
        settled += 1;
        // Simulate invalidateQueries completing with the same unchanged list.
        controller.onPluginsLoaded();
      },
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    controller.onOnline();
    clock.advance(100);
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.already-offline"]);
    assert.equal(settled, 1);

    // Extra refetches of the unchanged list never trigger another check.
    controller.onPluginsLoaded();
    await flushMicrotasks();
    assert.deepEqual(checked, ["generate.already-offline"]);
    assert.equal(settled, 1);
  });

  test("offline during a plugin-list refetch clears the deferred check (B1)", async () => {
    const clock = createFakeClock();
    const checked: string[] = [];
    let fetching = true;
    let view: PluginsView = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: null }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      isPluginsFetching: () => fetching,
      checkHealth: async (id) => {
        checked.push(id);
        return { status: "ok", message: "" };
      },
      onSettled: () => undefined,
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    controller.onOnline();
    clock.advance(100);
    controller.onOffline();

    fetching = false;
    view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "Cannot reach ComfyUI" }),
    ]);
    controller.onPluginsLoaded();
    await flushMicrotasks();
    assert.deepEqual(checked, []);
  });

  test("sends nothing when all plugins are healthy", async () => {
    const clock = createFakeClock();
    let calls = 0;
    let settled = 0;
    const view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: null }),
      makePlugin({ id: "generate.remote-ok", runner: "remote", unavailableReason: null }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: async () => {
        calls += 1;
      },
      onSettled: () => {
        settled += 1;
      },
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    controller.onOnline();
    clock.advance(200);
    await flushMicrotasks();
    assert.equal(calls, 0);
    assert.equal(settled, 0);
  });

  test("handles errors (e.g. plugin removed on project switch) without failing the batch or leaking rejections", async () => {
    const clock = createFakeClock();
    const errors: string[] = [];
    const started: string[][] = [];
    let settled = 0;
    const view = makeView([
      makePlugin({ id: "generate.project-gone", runner: "in_process", unavailableReason: "offline" }),
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "offline" }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: async (id) => {
        if (id === "generate.project-gone") throw new Error("404 plugin not found");
        return { status: "ok", message: "" };
      },
      onStart: (ids) => started.push([...ids]),
      onError: (id) => errors.push(id),
      onSettled: () => {
        settled += 1;
      },
      debounceMs: 50,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    controller.onOnline();
    clock.advance(50);
    await flushMicrotasks();
    assert.deepEqual(started, [["generate.project-gone", "generate.comfyui-t2i"]]);
    assert.deepEqual(errors, ["generate.project-gone"]);
    assert.equal(settled, 1);
    assert.equal(controller.isRunning(), false);
  });

  test("dispose cancels pending timers, aborts in-flight checks, and suppresses onError/onSettled", async () => {
    const clock = createFakeClock();
    let aborted = false;
    let settled = 0;
    let errors = 0;
    let rejectPending: ((err: Error) => void) | null = null;
    const view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "offline" }),
    ]);

    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: (_id, signal) =>
        new Promise<void>((_resolve, reject) => {
          rejectPending = reject;
          signal.addEventListener("abort", () => {
            aborted = true;
            reject(new DOMException("Aborted", "AbortError"));
          });
        }),
      onError: () => {
        errors += 1;
      },
      onSettled: () => {
        settled += 1;
      },
      debounceMs: 100,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    });

    controller.onOnline();
    assert.equal(clock.pendingCount(), 1);
    controller.onOffline();
    assert.equal(clock.pendingCount(), 0);

    controller.onOnline();
    clock.advance(100);
    assert.equal(controller.isRunning(), true);
    controller.dispose();
    assert.equal(aborted, true);
    assert.equal(controller.isRunning(), false);
    assert.ok(rejectPending);

    controller.onOnline();
    controller.onOffline();
    controller.onPluginsLoaded();
    assert.equal(clock.pendingCount(), 0);

    await flushMicrotasks();
    assert.equal(errors, 0);
    assert.equal(settled, 0);
  });

  test("works with default timers", async () => {
    const checked: string[] = [];
    const view = makeView([
      makePlugin({ id: "generate.comfyui-t2i", runner: "in_process", unavailableReason: "offline" }),
    ]);
    const controller = createOnlineHealthController({
      getPlugins: () => view,
      checkHealth: async (id) => {
        checked.push(id);
      },
      onSettled: () => undefined,
      debounceMs: 10,
    });
    controller.onOnline();
    controller.onOnline();
    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.deepEqual(checked, ["generate.comfyui-t2i"]);
    controller.dispose();
  });
});
