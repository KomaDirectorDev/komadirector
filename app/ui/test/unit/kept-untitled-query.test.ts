// The list of kept untitled projects is read again at every opening, also at the second "no project
// open", which is the same opening (`none`) as the first; the last list stays until the answer comes.
import { QueryObserver } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { test } from "node:test";
import { keptUntitledQuery } from "../../src/core/keptUntitledQuery.ts";
import { createAppQueryClient } from "../../src/core/queryClient.ts";

/** What `Workbench`'s hook does, without React: one observer that lives through every switch. */
function watch() {
  // The app's own defaults: nothing goes stale by itself.
  const client = createAppQueryClient();
  const answers: ((folders: string[]) => void)[] = [];
  const read = () => new Promise<string[]>((resolve) => answers.push(resolve));
  const options = (opening: string | undefined) => keptUntitledQuery(["kept"], opening, read);
  const observer = new QueryObserver(client, options(undefined));
  const stop = observer.subscribe(() => {});
  const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
  return {
    reads: () => answers.length,
    list: () => observer.getCurrentResult().data,
    show: async (opening: string) => {
      observer.setOptions(options(opening));
      await settle();
    },
    answer: async (...folders: string[]) => {
      answers.at(-1)!(folders);
      await settle();
    },
    stop: () => {
      stop();
      client.clear();
    },
  };
}

test("no project, one opened and discarded, no project again: the list is read again", async (t) => {
  const kept = watch();
  t.after(kept.stop);
  assert.equal(kept.reads(), 0, "nothing is read before the project is known");
  await kept.show("none");
  await kept.answer("a", "b");
  await kept.show("o1"); // opens a
  await kept.answer("b");
  await kept.show("none"); // a was discarded
  assert.equal(kept.reads(), 3);
  assert.deepEqual(kept.list(), ["b"], "not the first visit's list, which had a");
  await kept.answer("b", "c");
  assert.deepEqual(kept.list(), ["b", "c"]);
});

test("the last list stays until the next opening's answer, through two quick switches", async (t) => {
  const kept = watch();
  t.after(kept.stop);
  await kept.show("o1");
  await kept.answer("a", "b");
  for (const opening of ["o2", "o3"]) {
    await kept.show(opening);
    assert.deepEqual(kept.list(), ["a", "b"], opening);
  }
  await kept.answer("a");
  assert.deepEqual(kept.list(), ["a"]);
});
