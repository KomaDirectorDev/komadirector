// The order in which settings are written: one write of a setting at a time, the last choice last.
import { createCoreClient } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { coreKey, settingKeyOf } from "../../src/core/coreLaunch.ts";
import { settingWriteWaits, settingWritesAnswered, settingWritesPending, writeSettingInOrder } from "../../src/core/settingWrites.ts";

/** A request the test answers. */
function request() {
  let answer!: (value: string) => void;
  let refuse!: (error: Error) => void;
  const promise = new Promise<string>((resolve, reject) => {
    answer = resolve;
    refuse = reject;
  });
  return { promise, answer, refuse };
}
const core = coreKey(createCoreClient({ baseUrl: "http://127.0.0.1:1", token: "test" }));
const theme = settingKeyOf(core, "theme");
const width = settingKeyOf(core, "width");
const tick = () => new Promise((resolve) => setTimeout(resolve, 5));

describe("writing settings in order", () => {
  test("the first write goes out at once, the next ones each after the answer before", async () => {
    const sent: string[] = [];
    const [first, second, third] = [request(), request(), request()];
    const send = (name: string, { promise }: ReturnType<typeof request>) => writeSettingInOrder(theme, () => {
      sent.push(name);
      return promise;
    });
    const one = send("dark", first);
    assert.deepEqual(sent, ["dark"], "nothing waits when no write is on its way");
    const two = send("light", second);
    const three = send("dark again", third);
    await tick();
    assert.deepEqual(sent, ["dark"]);
    first.answer("1");
    await tick();
    assert.deepEqual(sent, ["dark", "light"]);
    second.answer("2");
    await tick();
    assert.deepEqual(sent, ["dark", "light", "dark again"]);
    assert.equal(settingWriteWaits(theme), true);
    third.answer("3");
    assert.deepEqual(await Promise.all([one, two, three]), ["1", "2", "3"], "each write gets its own answer");
    await tick();
    assert.equal(settingWriteWaits(theme), false);
    assert.equal(settingWritesPending(), false);
  });

  test("a refused write does not hold up the next one, and is refused only for its own caller", async () => {
    const [first, second] = [request(), request()];
    const one = writeSettingInOrder(theme, () => first.promise);
    const two = writeSettingInOrder(theme, () => second.promise);
    first.refuse(new Error("disk full"));
    second.answer("saved");
    await assert.rejects(one, /disk full/);
    assert.equal(await two, "saved");
  });

  test("another setting does not wait", async () => {
    const first = request();
    const held = writeSettingInOrder(theme, () => first.promise);
    assert.equal(settingWriteWaits(width), false);
    assert.equal(await writeSettingInOrder(width, () => Promise.resolve("saved")), "saved");
    first.answer("saved");
    await held;
  });

  test("closing waits for all writes, those made meanwhile included, but not for ever", async () => {
    assert.equal(await settingWritesAnswered(1_000), true, "nothing on its way");
    const [first, second] = [request(), request()];
    const one = writeSettingInOrder(theme, () => first.promise);
    let done = false;
    const answered = settingWritesAnswered(5_000).then((all) => {
      done = true;
      return all;
    });
    const two = writeSettingInOrder(theme, () => second.promise);
    first.answer("1");
    await one;
    await tick();
    assert.equal(done, false, "the second write is still on its way");
    second.answer("2");
    assert.equal(await answered, true);
    await two;

    const stuck = request();
    const never = writeSettingInOrder(theme, () => stuck.promise);
    assert.equal(await settingWritesAnswered(20), false, "a core that does not answer");
    stuck.answer("late");
    await never;
  });
});
