// Setting writes racing with `GET /settings`: calls the same `beforeSettingWrite`,
// `afterSettingWrite`, and `onSettingWriteError` functions as `useSetting` against a real
// TanStack QueryClient + QueryObserver.
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { type CoreKey, keys, settingKeyOf } from "../../src/core/coreLaunch.ts";
import { type ReadFor, ifReadFor, readForScope } from "../../src/core/readFor.ts";
import {
  type CachedSettings,
  SEEDED_SETTINGS_SCOPE,
  afterSettingWrite,
  applySettingWrite,
  beforeSettingWrite,
  cancelSettingsRead,
  modeRevision,
  onSettingWriteError,
  revertSettingWrite,
  settingsModeRevision,
  showSetting,
  writeSettingShownWhenTaken,
} from "../../src/core/settingCache.ts";
import { settingWriteWaits, writeSettingInOrder } from "../../src/core/settingWrites.ts";

interface FakeSettings extends CachedSettings {
  values: Record<string, unknown>;
  assistantModeRevision: number;
}

const snapshot = (values: Record<string, unknown>, assistantModeRevision = 0): FakeSettings => ({
  values: { ...values },
  assistantModeRevision,
});

const tick = () => new Promise((resolve) => setTimeout(resolve, 10));

/** Controllable reads resolved or rejected in any order. */
function heldReads() {
  const pending: Array<{ resolve: (v: FakeSettings) => void; reject: (e: Error) => void }> = [];
  const read = () =>
    new Promise<FakeSettings>((resolve, reject) => {
      pending.push({ resolve, reject });
    });
  return { pending, read };
}

/**
 * Wires `beforeSettingWrite`, `afterSettingWrite`, and `onSettingWriteError` (the exact code
 * `useSetting` delegates to) onto a real TanStack QueryClient + QueryObserver.
 */
function harness(
  t: { after: (fn: () => void) => void },
  base = "http://core-1",
  { retry = false as boolean | number, initialSession = "S1" as string | null } = {},
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry } } });
  const key = ["core", base, "settings"] as const;
  let session: string | null = initialSession;
  const reads = heldReads();
  const observer = new QueryObserver<ReadFor<FakeSettings>>(client, {
    queryKey: key,
    queryFn: () => readForScope(() => session, reads.read),
  });
  const unsub = observer.subscribe(() => undefined);
  t.after(() => {
    unsub();
    client.clear();
  });

  let seq = 0;
  const latest = new Map<string, number>();
  let lastError: Error | null = null;
  let pendingWrite: { token: number; value: unknown } | null = null;

  const write = (
    settingKey: string,
    value: unknown,
    send: () => Promise<FakeSettings>,
    { sessionScoped = false, origin = session, whenTaken = false }: { sessionScoped?: boolean; origin?: string | null; whenTaken?: boolean } = {},
  ) => {
    const token = ++seq;
    const mapKey = settingKeyOf(base as CoreKey, settingKey);
    latest.set(mapKey, token);
    pendingWrite = { token, value };
    const shared = {
      queryClient: client,
      queryKey: key,
      key: settingKey,
      settingKey: mapKey,
      origin,
      sessionScoped,
      isLatest: () => latest.get(mapKey) === token,
      shownSession: () => session,
    };
    const clearPending = () => {
      if (pendingWrite?.token === token) pendingWrite = null;
    };
    if (whenTaken) {
      return writeSettingInOrder(mapKey, () => writeSettingShownWhenTaken<FakeSettings>({ ...shared, value }, send)).then(
        () => true,
        () => false,
      );
    }
    if (settingWriteWaits(mapKey)) showSetting<FakeSettings>(shared, value);
    return writeSettingInOrder(mapKey, async () => {
      const context = await beforeSettingWrite<FakeSettings>({ ...shared, value });
      try {
        const view = await send();
        await afterSettingWrite<FakeSettings>({
          ...shared,
          view,
          value,
          context,
          clearPending,
          clearError: () => (lastError = null),
        });
        return true;
      } catch (error) {
        await onSettingWriteError<FakeSettings>({
          ...shared,
          error,
          context,
          clearPending,
          setError: (e) => (lastError = e),
        });
        return false;
      }
    });
  };

  return {
    client,
    key,
    reads,
    observer,
    setSession: (next: string | null) => {
      session = next;
    },
    data: () => observer.getCurrentResult().data,
    values: () => observer.getCurrentResult().data?.values,
    scopedValues: () => ifReadFor(observer.getCurrentResult().data, session)?.values,
    error: () => lastError,
    write,
  };
}

/** For each test on its own, so that one that hangs is named. */
const LIMIT = { timeout: 5_000 };

describe("settings cache coordination", () => {
  test("a pre-write GET /settings answering last never replaces the written key, and other keys are taken", LIMIT, async (t) => {
    const h = harness(t);
    assert.equal(h.reads.pending.length, 1, "initial GET /settings is in flight");

    // User opens the dock while the initial GET /settings is still on its way.
    const ok = await h.write("ui.assistant.open", true, async () =>
      snapshot({ "ui.assistant.open": true, "ui.theme": "dark" }),
    );
    assert.equal(ok, true);
    assert.deepEqual(h.values(), { "ui.assistant.open": true, "ui.theme": "dark" });

    // Even if the follow-up post-write read finishes FIRST and the old pre-write read arrives LAST,
    // the old read was cancelled and never overwrites the written key.
    assert.equal(h.reads.pending.length, 2, "a fresh post-write read was started");
    h.reads.pending[1]!.resolve(snapshot({ "ui.assistant.open": true, "ui.theme": "dark", "ui.arrange.thumbSize": "large" }));
    await tick();
    assert.deepEqual(h.values(), { "ui.assistant.open": true, "ui.theme": "dark", "ui.arrange.thumbSize": "large" });

    // Now the stale pre-write GET /settings resolves LAST with the old value.
    h.reads.pending[0]!.resolve(snapshot({ "ui.assistant.open": false, "ui.theme": "light" }));
    await tick();
    assert.equal(h.values()?.["ui.assistant.open"], true, "old pre-write read answering last never replaces the written key");
    assert.equal(h.values()?.["ui.theme"], "dark", "old pre-write read does not overwrite newer keys either");
  });

  test("while the first write waits for its answer, other settings still load from the initial read (B1)", LIMIT, async (t) => {
    const h = harness(t);
    assert.equal(h.reads.pending.length, 1);

    // Theme write starts while nothing is cached and stays unanswered.
    let finishPut!: (v: FakeSettings) => void;
    const put = h.write("ui.theme", "light", () => new Promise<FakeSettings>((r) => (finishPut = r)));
    await tick();

    // The initial GET /settings answers while the theme write is still waiting.
    h.reads.pending[0]!.resolve(snapshot({ "ui.assistant.open": true, "ui.theme": "dark" }));
    await tick();
    assert.equal(h.values()?.["ui.assistant.open"], true, "other settings load immediately while the first write waits");

    // When the theme write finally finishes, the written value wins and other keys stay.
    finishPut(snapshot({ "ui.assistant.open": true, "ui.theme": "light" }));
    assert.equal(await put, true);
    assert.deepEqual(h.values(), { "ui.assistant.open": true, "ui.theme": "light" });
  });

  test("session-scoped values (assistant.mode) do not come from a seeded write answer until a read succeeds", LIMIT, async (t) => {
    // With a project open ("S1")
    const h = harness(t, "http://core-1", { initialSession: "S1" });
    await h.write("ui.theme", "light", async () =>
      snapshot({ "ui.theme": "light", "assistant.mode": "plan" }, 2),
    );
    assert.equal(h.values()?.["ui.theme"], "light", "non-session-scoped key is available from seed");
    assert.equal(h.data()?.readFor, SEEDED_SETTINGS_SCOPE);
    assert.equal(h.scopedValues(), undefined, "session-scoped mode is hidden until a real GET /settings succeeds");

    // Once a real read succeeds, the mode shows for this session.
    h.reads.pending[1]!.resolve(snapshot({ "ui.theme": "light", "assistant.mode": "plan" }, 2));
    await tick();
    assert.equal(h.scopedValues()?.["assistant.mode"], "plan");

    // With no project open (session === null), seeded write still hides session-scoped values.
    const hNoProject = harness(t, "http://core-2", { initialSession: null });
    await hNoProject.write("ui.assistant.open", true, async () =>
      snapshot({ "ui.assistant.open": true, "assistant.mode": "auto" }, 1),
    );
    assert.equal(hNoProject.values()?.["ui.assistant.open"], true);
    assert.equal(hNoProject.scopedValues(), undefined, "null session does not match SEEDED_SETTINGS_SCOPE");
  });

  test("a read that starts while a write is in flight and answers last does not overwrite the written key", LIMIT, async (t) => {
    const h = harness(t);
    h.reads.pending[0]!.resolve(snapshot({ "ui.assistant.open": false, "ui.theme": "light" }));
    await tick();

    let finishPut!: (v: FakeSettings) => void;
    const put = h.write("ui.assistant.open", true, () => new Promise<FakeSettings>((r) => (finishPut = r)));
    await tick();

    // While PUT is in flight, a settings read starts (e.g. from hello or another event) and reads old state.
    void h.client.invalidateQueries({ queryKey: h.key });
    await tick();
    assert.equal(h.reads.pending.length, 2);

    // PUT succeeds first.
    finishPut(snapshot({ "ui.assistant.open": true, "ui.theme": "light" }));
    await put;
    assert.equal(h.values()?.["ui.assistant.open"], true);

    // Fresh post-write read resolves first, then the cancelled in-flight read resolves last.
    assert.equal(h.reads.pending.length, 3);
    h.reads.pending[2]!.resolve(snapshot({ "ui.assistant.open": true, "ui.theme": "dark" }));
    await tick();
    h.reads.pending[1]!.resolve(snapshot({ "ui.assistant.open": false, "ui.theme": "light" }));
    await tick();
    assert.deepEqual(h.values(), { "ui.assistant.open": true, "ui.theme": "dark" });
  });

  test("a failing GET /settings leaves the written value in place", LIMIT, async (t) => {
    const h = harness(t);
    assert.equal(h.reads.pending.length, 1);

    const ok = await h.write("ui.assistant.open", true, async () =>
      snapshot({ "ui.assistant.open": true, "ui.theme": "system" }),
    );
    assert.equal(ok, true);

    // Both the cancelled initial read and the follow-up read fail.
    h.reads.pending[0]!.reject(new Error("network down"));
    assert.equal(h.reads.pending.length, 2);
    h.reads.pending[1]!.reject(new Error("500 internal error"));
    await tick();

    assert.equal(h.values()?.["ui.assistant.open"], true, "failed reads leave the written value");
  });

  test("a write refused or lost goes back to the core's value without joining an old pre-write read (B1)", LIMIT, async (t) => {
    const h = harness(t);
    // Case 1: nothing cached yet, initial read in flight, write answer lost (core actually saved true).
    const failed1 = h.write("ui.assistant.open", true, async () => {
      throw new Error("connection dropped");
    });
    await tick();
    assert.equal(h.reads.pending.length, 2, "onError cancelled the pre-write read and started a fresh one");
    h.reads.pending[1]!.resolve(snapshot({ "ui.assistant.open": true }));
    assert.equal(await failed1, false);
    // Old pre-write read answering last is ignored.
    h.reads.pending[0]!.resolve(snapshot({ "ui.assistant.open": false }));
    await tick();
    assert.equal(h.values()?.["ui.assistant.open"], true);

    // Case 2: cached value exists, write refused -> optimistic patch is rolled back.
    const failed2 = h.write("ui.assistant.open", false, async () => {
      throw new Error("disk full");
    });
    await tick();
    h.reads.pending[2]!.resolve(snapshot({ "ui.assistant.open": true }));
    assert.equal(await failed2, false);
    assert.equal(h.values()?.["ui.assistant.open"], true);
    assert.match(h.error()?.message ?? "", /disk full/);
  });

  test("a later change from elsewhere still shows", LIMIT, async (t) => {
    const h = harness(t);
    await h.write("ui.assistant.open", true, async () => snapshot({ "ui.assistant.open": true }));
    h.reads.pending[1]!.resolve(snapshot({ "ui.assistant.open": true }));
    await tick();

    // Another client changes ui.assistant.open to false and triggers settings.changed -> invalidateQueries.
    void h.client.invalidateQueries({ queryKey: h.key });
    await tick();
    assert.equal(h.reads.pending.length, 3);
    h.reads.pending[2]!.resolve(snapshot({ "ui.assistant.open": false }));
    await tick();
    assert.equal(h.values()?.["ui.assistant.open"], false);
  });

  test("two quick writes of the same key before the first read keep the latest value, or roll back on refusal", LIMIT, async (t) => {
    const h = harness(t);
    let resolveFirst!: (v: FakeSettings) => void;
    let resolveSecond!: (v: FakeSettings) => void;
    const first = h.write("ui.theme", "dark", () => new Promise<FakeSettings>((r) => (resolveFirst = r)));
    const second = h.write("ui.theme", "light", () => new Promise<FakeSettings>((r) => (resolveSecond = r)));
    await tick();

    resolveFirst(snapshot({ "ui.theme": "dark" }));
    assert.equal(await first, true);
    await tick();
    resolveSecond(snapshot({ "ui.theme": "light" }));
    assert.equal(await second, true);

    // Pre-write read answering late does not overwrite the second write.
    h.reads.pending[0]!.resolve(snapshot({ "ui.theme": "system" }));
    await tick();
    assert.equal(h.values()?.["ui.theme"], "light");

    // Now a third write is refused: goes back to the saved "light".
    const third = h.write("ui.theme", "dark", async () => {
      throw new Error("refused");
    });
    await tick();
    h.reads.pending.at(-1)!.resolve(snapshot({ "ui.theme": "light" }));
    assert.equal(await third, false);
    assert.equal(h.values()?.["ui.theme"], "light");
  });

  test("a write followed at once by a core restart shows the restarted core's settings", LIMIT, async (t) => {
    const h = harness(t, "http://core-1");
    await h.write("ui.assistant.open", true, async () => snapshot({ "ui.assistant.open": true }));

    // Core restarts on the same base URL: `hello` invalidates the settings query.
    void h.client.invalidateQueries({ queryKey: h.key });
    await tick();
    h.reads.pending.at(-1)!.resolve(snapshot({ "ui.assistant.open": true, "ui.theme": "dark" }));
    await tick();
    assert.deepEqual(h.values(), { "ui.assistant.open": true, "ui.theme": "dark" });

    // Core restarts on a new port (new base URL): completely separate query key.
    const h2 = harness(t, "http://core-2");
    h2.reads.pending[0]!.resolve(snapshot({ "ui.assistant.open": false }));
    await tick();
    assert.equal(h2.values()?.["ui.assistant.open"], false);
  });

  test("cancelSettingsRead discards an in-flight read when its old answer arrives last", LIMIT, async (t) => {
    const h = harness(t);
    assert.equal(h.reads.pending.length, 1);

    const wasFetching = await cancelSettingsRead(h.client, h.key);
    assert.equal(wasFetching, true);
    h.client.setQueryData<ReadFor<FakeSettings>>(h.key, {
      ...snapshot({ "ui.assistant.open": true }),
      readFor: SEEDED_SETTINGS_SCOPE,
    });

    // Old answer arrives last with no follow-up read to rescue it.
    h.reads.pending[0]!.resolve(snapshot({ "ui.assistant.open": false }));
    await tick();
    assert.equal(h.values()?.["ui.assistant.open"], true, "cancelled read answering last must not overwrite the cache");
  });

  test("settingsModeRevision ignores a seeded cache entry so mode upgrades never name an unshown revision (B1)", LIMIT, async (t) => {
    assert.equal(settingsModeRevision(undefined), 0);
    const h = harness(t, "http://core-1", { initialSession: "S1" });
    // Another client chose Plan (revision 5) and the page missed that event; the user writes theme first.
    await h.write("ui.theme", "light", async () =>
      snapshot({ "ui.theme": "light", "assistant.mode": "plan" }, 5),
    );
    assert.equal(h.data()?.readFor, SEEDED_SETTINGS_SCOPE);
    assert.equal(settingsModeRevision(h.data()), 0, "seeded entry must not contribute its assistantModeRevision");
    assert.equal(Math.max(settingsModeRevision(h.data()), 4), 4, "mode upgrade names the status revision (4), not the unshown seed revision (5)");

    // Once a real GET /settings succeeds, its revision is used.
    h.reads.pending[1]!.resolve(snapshot({ "ui.theme": "light", "assistant.mode": "plan" }, 5));
    await tick();
    assert.equal(settingsModeRevision(h.data()), 5);
  });

  test("after a seed with no read in flight, afterSettingWrite reads again once and stops if reads keep failing (B2)", LIMIT, async (t) => {
    const h = harness(t, "http://core-1", { initialSession: "S1" });
    // Initial read fails so no read is in flight when the write runs.
    h.reads.pending[0]!.reject(new Error("temporary outage"));
    await tick();
    assert.equal(h.client.isFetching({ queryKey: h.key, exact: true }), 0);

    // User changes theme with no read in flight and no settings.changed event.
    await h.write("ui.theme", "light", async () =>
      snapshot({ "ui.theme": "light", "assistant.mode": "plan" }, 2),
    );
    assert.equal(h.reads.pending.length, 2, "seeded cache triggers a fresh GET /settings even when no read was in flight");

    // If the core's reads keep failing, it stops after that read (no endless chain) and keeps the written value.
    h.reads.pending[1]!.reject(new Error("still failing"));
    await tick();
    assert.equal(h.reads.pending.length, 2, "failed follow-up read does not cause an endless loop");
    assert.equal(h.values()?.["ui.theme"], "light");

    // Once the core recovers and a later write runs while still seeded, the follow-up read succeeds and shows the mode.
    await h.write("ui.theme", "dark", async () =>
      snapshot({ "ui.theme": "dark", "assistant.mode": "plan" }, 2),
    );
    assert.equal(h.reads.pending.length, 3);
    h.reads.pending[2]!.resolve(snapshot({ "ui.theme": "dark", "assistant.mode": "plan" }, 2));
    await tick();
    assert.equal(h.scopedValues()?.["assistant.mode"], "plan");
  });

  test("applySettingWrite and revertSettingWrite preserve sessionScoped rules", LIMIT, () => {
    // Empty cache is not seeded for sessionScoped writes.
    assert.equal(
      applySettingWrite(undefined, snapshot({ "assistant.mode": "plan" }, 3), "assistant.mode", "plan", true),
      undefined,
    );

    const existing: ReadFor<FakeSettings> = { values: { "assistant.mode": "plan" }, assistantModeRevision: 3, readFor: "S1" };

    // Older revision from core does not overwrite newer cache.
    const kept = applySettingWrite(existing, snapshot({ "assistant.mode": "manual" }, 2), "assistant.mode", "manual", true);
    assert.equal(kept, existing);

    // Newer revision updates key and revision; undefined deletes the key.
    const cleared = applySettingWrite(existing, snapshot({}, 4), "assistant.mode", "manual", true);
    assert.deepEqual(cleared, { values: {}, assistantModeRevision: 4, readFor: "S1" });

    const updated = applySettingWrite(cleared, snapshot({ "assistant.mode": "auto" }, 5), "assistant.mode", "auto", true);
    assert.deepEqual(updated, { values: { "assistant.mode": "auto" }, assistantModeRevision: 5, readFor: "S1" });

    // revertSettingWrite handles undefined cache, undefined previous (deletes key), and defined previous.
    assert.equal(revertSettingWrite(undefined, "ui.theme", "dark"), undefined);
    assert.deepEqual(revertSettingWrite(existing, "assistant.mode", undefined)?.values, {});
    assert.deepEqual(revertSettingWrite(existing, "assistant.mode", "manual")?.values, { "assistant.mode": "manual" });
  });

  test("modeRevision takes no revision from a seeded entry, else the higher of the settings and the status", LIMIT, (t) => {
    const client = new QueryClient();
    t.after(() => client.clear());
    const core = "launch-mode" as CoreKey;
    assert.equal(modeRevision(client, core), 0);
    client.setQueryData(keys.assistant(core), { modeRevision: 4 });
    client.setQueryData(keys.settings(core), { ...snapshot({}, 5), readFor: SEEDED_SETTINGS_SCOPE });
    assert.equal(modeRevision(client, core), 4, "the seed's revision belongs to a mode that is not shown");
    client.setQueryData(keys.settings(core), { ...snapshot({}, 5), readFor: "S1" });
    assert.equal(modeRevision(client, core), 5);
  });

  test("a default plugin is shown once the core has it, and a late older read does not replace it", LIMIT, async (t) => {
    const h = harness(t, "launch-plugin");
    const key = "plugins.default.prompt";
    assert.equal(await h.write(key, "prompt.a", async () => snapshot({ [key]: "prompt.a", "ui.theme": "dark" }), { whenTaken: true }), true);
    h.reads.pending[0]!.resolve(snapshot({ "ui.theme": "dark" }));
    h.reads.pending[1]!.reject(new Error("read failed"));
    await tick();
    assert.deepEqual(h.values(), { [key]: "prompt.a", "ui.theme": "dark" });

    // Not shown ahead: a workspace would start with a plugin that is not saved.
    let refuse!: (e: Error) => void;
    const refused = h.write(key, "prompt.b", () => new Promise<FakeSettings>((_, reject) => (refuse = reject)), { whenTaken: true });
    await tick();
    assert.equal(h.values()?.[key], "prompt.a");
    refuse(new Error("disk full"));
    await tick();
    h.reads.pending.at(-1)!.reject(new Error("read failed"));
    assert.equal(await refused, false);
    assert.equal(h.values()?.[key], "prompt.a");

    // Back to Auto: the key is gone, not stored as undefined.
    await h.write(key, undefined, async () => snapshot({ "ui.theme": "dark" }), { whenTaken: true });
    assert.deepEqual(h.values(), { "ui.theme": "dark" });
  });

  test("while every read fails, quick changes end at the last one the core took", LIMIT, async (t) => {
    const choices = ["a", "b", "c"];
    /** One row of three changes; bit i of `taken`: the core takes change i. Every read after the first fails. */
    const row = async (whenTaken: boolean, cached: boolean, taken: number) => {
      const name = `cached ${cached}, shown when taken ${whenTaken}, taken ${taken.toString(2)}`;
      const h = harness(t, `launch-row ${name}`);
      if (cached) h.reads.pending[0]!.resolve(snapshot({ "ui.theme": "before" }));
      else h.reads.pending[0]!.reject(new Error("read failed"));
      await tick();
      h.observer.setOptions({ queryKey: h.key, queryFn: () => Promise.reject(new Error("read failed")), retry: false });

      let core: string | undefined = cached ? "before" : undefined;
      const writes: Promise<boolean>[] = [];
      for (const [i, choice] of choices.entries()) {
        const send = async () => {
          await tick();
          if ((taken & (2 ** i)) === 0) throw new Error("refused");
          core = choice;
          return snapshot({ "ui.theme": choice });
        };
        writes.push(h.write("ui.theme", choice, send, { whenTaken }));
        await new Promise((resolve) => setTimeout(resolve, 1));
      }
      await Promise.all(writes);
      await tick();
      assert.equal(h.values()?.["ui.theme"], core, name);
    };
    const rows = [false, true].flatMap((whenTaken) => [false, true].flatMap((cached) => Array.from({ length: 2 ** choices.length }, (_, taken) => row(whenTaken, cached, taken))));
    await Promise.all(rows); // Side by side: each has its own client and core launch.
  });

  for (const first of ["taken", "refused"] as const) {
    test(`a refused change goes back to another client's value read since, not to one kept from an earlier change that was ${first}`, LIMIT, async (t) => {
      const h = harness(t, `launch-kept-${first}`);
      const refuse = () => Promise.reject(new Error("refused"));
      h.reads.pending[0]!.resolve(snapshot({ "ui.theme": "t0" }));
      await tick();

      const change = h.write("ui.theme", "a", first === "taken" ? async () => snapshot({ "ui.theme": "a" }) : refuse);
      await tick();
      if (first === "refused") h.reads.pending.at(-1)!.resolve(snapshot({ "ui.theme": "t0" }));
      assert.equal(await change, first === "taken");

      // Another client sets X, and its event has the settings read again.
      void h.client.invalidateQueries({ queryKey: h.key });
      await tick();
      h.reads.pending.at(-1)!.resolve(snapshot({ "ui.theme": "X" }));
      await tick();
      assert.equal(h.values()?.["ui.theme"], "X");

      const second = h.write("ui.theme", "b", refuse);
      await tick();
      h.reads.pending.at(-1)!.reject(new Error("read failed"));
      assert.equal(await second, false);
      assert.equal(h.values()?.["ui.theme"], "X");
    });
  }
});
