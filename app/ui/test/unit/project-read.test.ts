// The read behind `useProject` when it fails, with the app's query client and a fake core: what is shown stays, also
// while `/health` does not answer, but not once the core names another opening, which the page may not have heard of.
import { createCoreClient } from "@komadirector/core-client";
import { QueryObserver } from "@tanstack/react-query";
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { coreKey, keys } from "../../src/core/coreLaunch.ts";
import { type ProjectView, noteTransition, readOpenProject } from "../../src/core/projectRead.ts";
import { ProjectOverError, projectScreen } from "../../src/core/projectScope.ts";
import { createAppQueryClient } from "../../src/core/queryClient.ts";

const LIMIT = { timeout: 15_000 };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

/**
 * The project query over a core that has opening A open and has answered once. `core` is what it does from then on:
 * `reads`, whether `/project` works, and `health`, the opening `/health` names or "hangs" (it ends only when given up).
 */
async function setup(t: { after: (fn: () => void) => void }) {
  const core = { opening: "A", reads: true, health: "A", asked: 0 };
  const client = createCoreClient({ baseUrl: "http://127.0.0.1:48002", token: "token-of-the-test" }, async (input) => {
    const request = input as Request;
    if (new URL(request.url).pathname === "/project") {
      return core.reads ? json({ opening: core.opening, session: core.opening, revision: 1 }) : json({ error: { type: "InternalError", message: "broken" } }, 500);
    }
    core.asked += 1;
    if (core.health !== "hangs") return json({ opening: core.health });
    return new Promise<Response>((_, reject) => request.signal.addEventListener("abort", () => reject(new Error("given up"))));
  });
  const queries = createAppQueryClient();
  const key = keys.project(coreKey(client));
  const observer = new QueryObserver<ProjectView | null>(queries, { queryKey: key, queryFn: () => readOpenProject(queries, client) });
  const alive = setInterval(() => undefined, 1_000); // the time limit of a request alone does not keep Node running
  t.after(observer.subscribe(() => undefined));
  t.after(() => {
    clearInterval(alive);
    queries.clear();
  });
  const now = () => observer.getCurrentResult();
  /** Waits until the query is idle and answers what the window shows then; fails after `ms`. */
  const settled = async (ms = 5_000) => {
    const deadline = Date.now() + ms;
    while (now().isFetching) {
      if (Date.now() > deadline) throw new Error(`the read had not ended after ${ms} ms`);
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    return projectScreen(now());
  };
  assert.equal((await settled()).body, "workspace");
  return { core, launch: coreKey(client), now, settled, changed: () => void queries.invalidateQueries({ queryKey: key }), readAgain: () => void observer.refetch() };
}

describe("a project read that fails", { concurrency: true }, () => {
  test("a switch the page did not hear of takes the old workspace away", LIMIT, async (t) => {
    const { core, now, settled, changed } = await setup(t);
    Object.assign(core, { opening: "B", reads: false, health: "B" });
    changed();
    const screen = await settled();
    assert.equal(screen.body, "error");
    assert.ok(screen.failed instanceof ProjectOverError);
    assert.equal(screen.failed.message, "broken");
    core.reads = true;
    changed();
    assert.deepEqual(await settled(), { body: "workspace", failed: null });
    assert.equal(now().data?.opening, "B");
  });

  test("the workspace stays while the core names its opening", LIMIT, async (t) => {
    const { core, settled, changed } = await setup(t);
    core.reads = false;
    changed();
    const screen = await settled();
    assert.deepEqual([screen.body, screen.failed?.message], ["workspace", "broken"]);
    assert.ok(core.asked > 0);
  });

  test("a switch the page heard of needs no question", LIMIT, async (t) => {
    const { core, launch, settled, changed } = await setup(t);
    Object.assign(core, { reads: false, health: "hangs" });
    noteTransition(launch, "A", "B");
    changed();
    assert.equal((await settled()).body, "error");
    assert.equal(core.asked, 0);
  });

  test("a /health that never answers holds up neither the error nor Read again", LIMIT, async (t) => {
    const { core, now, settled, changed, readAgain } = await setup(t);
    Object.assign(core, { reads: false, health: "hangs" });
    changed();
    const screen = await settled();
    assert.deepEqual([screen.body, screen.failed?.message], ["workspace", "broken"]);
    assert.equal(core.asked, 2, "the read was tried again");
    core.reads = true;
    readAgain();
    assert.deepEqual(await settled(), { body: "workspace", failed: null });
    assert.equal(now().data?.opening, "A");
  });
});
