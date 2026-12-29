// Changes carry the opening captured when the user acted (the scope never fills one in), a refusal because
// the project changed reads it again, and late answers are not admitted (
// docs/design/project-opening.md).
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  OPENING_HEADER,
  ProjectOverError,
  SESSION_HEADER,
  type Scoped,
  openingHeader,
  openingOf,
  projectScope,
  projectScreen,
  projectVerdict,
  shownIsOver,
} from "../../src/core/projectScope.ts";

type OnResponse = (options: { request: Request; response: Response }) => Promise<Response>;

const view = (opening: string, revision = 0): Scoped => ({ opening, revision });

test("the scope never fills in an opening: a change goes out with the one it was made in, or none", () => {
  const scope = projectScope();
  assert.equal("onRequest" in scope, false, "no request hook: nothing reads the cache when a change goes out");
  assert.equal(openingHeader("a1")[OPENING_HEADER], "a1", "chosen in A, sent as A whatever is on screen");
  assert.equal(openingHeader(null)[OPENING_HEADER], "none", "chosen with no project open: never another opening");
  assert.equal(SESSION_HEADER, "X-Project-Session");
});

test("a change the core refused for naming no opening is reported as missing (428)", async () => {
  const reports: string[] = [];
  const onResponse = projectScope(() => {}, (kind, request, type) => reports.push(`${kind} ${request} ${type ?? ""}`.trim()))
    .onResponse as unknown as OnResponse;
  await onResponse({
    request: new Request("http://127.0.0.1:1/cuts/move", { method: "POST" }),
    response: new Response(JSON.stringify({ error: { type: "ProjectOpeningRequired", message: "m" } }), { status: 428 }),
  });
  assert.deepEqual(reports, ["missing POST /cuts/move", "stale POST /cuts/move ProjectOpeningRequired"]);
});

test("a change refused because the project changed reads it again; other refusals do not", async () => {
  let stale = 0;
  const reports: string[] = [];
  const onResponse = projectScope(() => stale++, (kind, request, type) => {
    if (kind === "stale") reports.push(`${kind} ${request} ${type}`);
  }).onResponse as unknown as OnResponse;
  const answer = (method: string, status: number, type: string | null) =>
    onResponse({
      request: new Request("http://127.0.0.1:1/assistant/mode", { method }),
      response: new Response(type === null ? "not json" : JSON.stringify({ error: { type, message: "m" } }), { status }),
    });
  for (const type of ["ProjectChangedError", "NoProjectOpenError", "ProjectOpeningRequired", "DiscardNotConfirmedError"]) {
    const response = await answer("PUT", type === "ProjectOpeningRequired" ? 428 : 409, type);
    assert.equal((await response.json() as { error: { type: string } }).error.type, type, "the caller still reads the refusal");
  }
  await answer("PUT", 409, "ProjectSavingError");
  await answer("PUT", 400, "ProjectChangedError");
  await answer("PUT", 409, null);
  await answer("GET", 409, "ProjectChangedError");
  assert.equal(stale, 4);
  assert.deepEqual(reports, [
    "stale PUT /assistant/mode ProjectChangedError",
    "stale PUT /assistant/mode NoProjectOpenError",
    "stale PUT /assistant/mode ProjectOpeningRequired",
    "stale PUT /assistant/mode DiscardNotConfirmedError",
  ]);
});

test("the opening on screen: the project's, none, or unknown before the first read", () => {
  assert.equal(openingOf(view("a1")), "a1");
  assert.equal(openingOf(null), "none");
  assert.equal(openingOf(undefined), undefined);
});

test("one rule admits every project response: reads, edits and lifecycle answers", () => {
  // No transition since the request went out: the same opening only moves forward.
  assert.equal(projectVerdict(view("a1", 3), view("a1", 4), 5, { seq: 2, to: "a1" }, false), "install");
  assert.equal(projectVerdict(view("a1", 3), view("a1", 3), 5, { seq: 2, to: "a1" }, false), "install");
  assert.equal(projectVerdict(view("a1", 3), view("a1", 2), 5, { seq: 2, to: "a1" }, false), "keep", "an older revision of the opening shown");
  assert.equal(projectVerdict(undefined, view("a1", 0), 1, undefined, false), "install", "the first answer");
  assert.equal(projectVerdict(undefined, null, 1, undefined, false), "install", "the first answer: no project");
  assert.equal(projectVerdict(view("a1", 4), view("c3", 0), 5, { seq: 2, to: "a1" }, false), "install", "another live opening with no transition seen: the core's word");
  // A retired opening is never installed, not even as the first state (held first read for A, then A->B).
  assert.equal(projectVerdict(undefined, view("a1", 5), 1, { seq: 2, to: "b2" }, true), "reread");
  assert.equal(projectVerdict(view("b2", 0), view("a1", 5), 1, { seq: 2, to: "b2" }, true), "reread", "a late edit for retired A while B loads");
  // A transition after the request went out, to another opening than the answer's: the answer is from before it.
  assert.equal(projectVerdict(view("b2", 0), null, 1, { seq: 2, to: "b2" }, false), "reread", "the empty state read before New");
  assert.equal(projectVerdict(undefined, null, 1, { seq: 2, to: "b2" }, false), "reread", "a first read of no project from before B opened");
  assert.equal(projectVerdict(view("a1", 0), view("b2", 0), 1, { seq: 2, to: "c3" }, false), "reread", "a lifecycle answer for B after another client opened C");
  // The request's own transition (its event came first) names the answer's opening: it is installed.
  assert.equal(projectVerdict(view("b2", 0), view("b2", 0), 1, { seq: 2, to: "b2" }, false), "install");
  assert.equal(projectVerdict(view("a1", 0), null, 1, { seq: 2, to: "none" }, false), "install", "Close's answer after its own event");
  assert.equal(projectVerdict(view("b2", 0), view("c3", 0), 1, { seq: 2, to: "b2" }, false), "reread", "a read for C started before the transition to B");
  assert.equal(projectVerdict(view("b2", 0), view("c3", 0), 3, { seq: 2, to: "b2" }, false), "install", "a read for C started after it");
});

test("a failing read takes no workspace away once a project was read", () => {
  const error = new Error("no answer");
  assert.deepEqual(projectScreen({ data: undefined, error: null }), { body: "loading", failed: null });
  assert.deepEqual(projectScreen({ data: undefined, error }), { body: "error", failed: error }, "no project read yet");
  assert.deepEqual(projectScreen({ data: null, error: null }), { body: "none", failed: null });
  assert.deepEqual(projectScreen({ data: null, error }), { body: "error", failed: error }, "no project was open");
  assert.deepEqual(projectScreen({ data: view("a1"), error: null }), { body: "workspace", failed: null });
  assert.deepEqual(projectScreen({ data: view("a1"), error }), { body: "workspace", failed: error });
  const over = new ProjectOverError(error);
  assert.deepEqual(projectScreen({ data: view("a1"), error: over }), { body: "error", failed: over }, "that project is not open any more");
  assert.equal(over.message, "no answer");
});

test("the opening the core names ends the one shown, unless a transition came since it was asked", () => {
  assert.equal(shownIsOver(view("a1"), "a1", 3, undefined), false);
  assert.equal(shownIsOver(view("a1"), "b2", 3, undefined), true, "a switch the page missed");
  assert.equal(shownIsOver(view("a1"), "none", 3, { seq: 2, to: "a1" }), true, "closed");
  assert.equal(shownIsOver(view("b2"), "a1", 3, { seq: 4, to: "b2" }), false, "an answer from before the switch to B");
});
