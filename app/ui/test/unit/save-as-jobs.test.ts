import { CoreError } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { saveAsWithJobs } from "../../src/frame/saveAsJobs.ts";

/** A core with these unfinished jobs: it refuses a Save as that does not name every one of them. */
function core(unfinished: string[]) {
  const sent: string[][] = [];
  const asked: string[][] = [];
  return {
    unfinished,
    sent,
    asked,
    steps: (answer: boolean) => ({
      send: (jobs: readonly string[]): Promise<string> => {
        sent.push([...jobs]);
        return unfinished.every((id) => jobs.includes(id))
          ? Promise.resolve("saved")
          : Promise.reject(new CoreError("JobsNotConfirmedError", "Jobs started since you were asked.", 409));
      },
      unfinished: () => Promise.resolve([...unfinished]),
      ask: (jobs: readonly string[]) => {
        asked.push([...jobs]);
        return Promise.resolve(answer);
      },
    }),
  };
}

describe("Save as with jobs to cancel", () => {
  test("the jobs agreed to are sent, and nothing more is asked", async () => {
    const { sent, asked, steps } = core(["a"]);
    assert.equal(await saveAsWithJobs(steps(true), ["a", "ended"]), "saved");
    assert.deepEqual(sent, [["a", "ended"]]);
    assert.deepEqual(asked, []);
  });

  test("a job started since is asked about with the jobs of now, then named", async () => {
    const { sent, asked, steps } = core(["b", "c"]);
    assert.equal(await saveAsWithJobs(steps(true), ["a", "b"]), "saved");
    assert.deepEqual(asked, [["b", "c"]]);
    assert.deepEqual(sent, [["a", "b"], ["b", "c"]]);
  });

  test("not agreeing saves nothing", async () => {
    const { sent, steps } = core(["a", "b"]);
    assert.equal(await saveAsWithJobs(steps(false), ["a"]), null);
    assert.equal(sent.length, 1);
  });

  test("a new job that ended before the list was read is not asked about", async () => {
    const state = core(["a", "b"]);
    const steps = state.steps(true);
    const saved = await saveAsWithJobs({
      ...steps,
      unfinished: () => {
        state.unfinished.splice(1);
        return steps.unfinished();
      },
    }, ["a"]);
    assert.equal(saved, "saved");
    assert.deepEqual(state.asked, []);
    assert.equal(state.sent.length, 2);
  });

  test("a refusal for a job the list never shows ends with the core's reason", async () => {
    const { sent, asked, steps } = core(["a", "hidden"]);
    await assert.rejects(saveAsWithJobs({ ...steps(true), unfinished: () => Promise.resolve(["a"]) }, ["a"]), /Jobs started/);
    assert.equal(sent.length, 2);
    assert.deepEqual(asked, []);
  });

  test("another error reaches the caller at once", async () => {
    const steps = core([]).steps(true);
    const failing = { ...steps, send: () => Promise.reject(new CoreError("CleanupConflict", "did not stop in time", 409)) };
    await assert.rejects(saveAsWithJobs(failing, ["a"]), /did not stop in time/);
  });
});
