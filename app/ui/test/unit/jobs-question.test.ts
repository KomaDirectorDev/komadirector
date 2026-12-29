import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { CLOSE_AGREED_MS, type CloseAgreed, agreeToCancel, agreementFor, stillUnfinished, unfinishedIds } from "../../src/frame/jobsQuestion.ts";
import { askAgainText, keepsProject } from "../../src/frame/leaving.ts";
import type { SaveNotice } from "../../src/frame/saveCheck.ts";

const JOBS = [
  { id: "done", state: "succeeded" }, { id: "runs", state: "running" }, { id: "waits", state: "queued" },
  { id: "failed", state: "failed" }, { id: "stopped", state: "cancelled" },
] as const;

describe("the question about jobs under way", () => {
  test("counts queued and running jobs", () => {
    assert.deepEqual(unfinishedIds(JOBS), ["runs", "waits"]);
    assert.deepEqual(unfinishedIds(undefined), []);
  });

  test("a job that ended or went away while the question is up no longer counts, and a new one does not", () => {
    assert.equal(stillUnfinished(["runs", "done", "gone"], JOBS), 1);
    assert.equal(stillUnfinished(["done"], JOBS), 0);
    assert.equal(stillUnfinished(["runs", "waits"], undefined), 2, "no list: as asked");
  });

  /** Runs the question with the jobs under way at each reading and the user's answers; tells what was asked. */
  async function asks(lists: string[][], answers: boolean[]) {
    const asked: [readonly string[], boolean][] = [];
    const agreed = await agreeToCancel(() => lists.shift()!, async (ids, changed) => {
      asked.push([ids, changed]);
      return answers.shift()!;
    });
    return { asked, agreed };
  }

  test("asks once about the same jobs, also when some of them ended meanwhile, and not at all without jobs", async () => {
    assert.deepEqual(await asks([[]], []), { asked: [], agreed: [] });
    assert.deepEqual(await asks([["a", "b"], ["b"]], [true]), { asked: [[["a", "b"], false]], agreed: ["a", "b"] });
    assert.deepEqual(await asks([["a"], []], [true]), { asked: [[["a"], false]], agreed: ["a"] });
    assert.deepEqual(await asks([["a"]], [false]), { asked: [[["a"], false]], agreed: null });
  });

  test("asks again about a job that started while the question was up, also when the first one ended", async () => {
    assert.deepEqual(await asks([["a"], ["a", "b"], ["a", "b"]], [true, true]),
      { asked: [[["a"], false], [["a", "b"], true]], agreed: ["a", "b"] });
    assert.deepEqual(await asks([["a"], ["b"]], [true, false]), { asked: [[["a"], false], [["b"], true]], agreed: null });
  });

  test("an agreement holds for the close it asks for, of the same project", () => {
    const agreed: CloseAgreed = { opening: "o1", jobs: ["runs"], told: { drafts: new Map(), results: [] }, at: 1_000, stop: null };
    const now = { opening: "o1", at: 1_500, shown: null };
    assert.equal(agreementFor(agreed, now), agreed);
    assert.equal(agreementFor(agreed, { ...now, opening: "o2" }), null);
    assert.equal(agreementFor(agreed, { ...now, at: 1_000 + CLOSE_AGREED_MS }), null, "a later close asks again");
    assert.equal(agreementFor(null, now), null);
  });

  test("after a stop it holds while the notice of that stop is up", () => {
    const stop: SaveNotice = { kind: "failed", text: "1 job result is not saved." };
    const agreed: CloseAgreed = { opening: "o1", jobs: ["runs"], told: { drafts: new Map(), results: [] }, at: 0, stop };
    const now = { opening: "o1", at: 10 * CLOSE_AGREED_MS, shown: stop };
    assert.equal(agreementFor(agreed, now), agreed);
    assert.equal(agreementFor(agreed, { ...now, shown: null }), null, "dismissed");
    assert.equal(agreementFor(agreed, { ...now, shown: { ...stop } }), null, "another notice");
  });

  test("Restart core takes the project off the screen, and is named when job results would be lost", () => {
    assert.equal(keepsProject("restart"), false);
    assert.equal(askAgainText("restart", 1, 1), "Choose Restart core again to leave without saving it.");
  });
});
