// The end-to-end tests' wait for a project switch, on a stand-in for the page: what ends it, and what it says
// when the switch does not come to an end.
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { test } from "node:test";
import type { Page } from "playwright-core";
import { projectSwitch } from "./project-switch.ts";

/** A page that only emits the events the wait listens to. */
class FakePage extends EventEmitter {
  readonly page = this as unknown as Page;
  send(route: string, method = "POST") {
    const request = { method: () => method, url: () => `http://127.0.0.1:1${route}`, failure: () => ({ errorText: "net::ERR_ABORTED" }) };
    this.emit("request", request);
    return { request, answer: (status: number) => this.emit("response", { request: () => request, status: () => status }) };
  }
  log(text: string) {
    this.emit("console", { text: () => text });
  }
}

test("it ends when the page finishes the command it sent, not with an earlier one or another request", async () => {
  const fake = new FakePage();
  let over = false;
  const waiting = projectSwitch(fake.page, "close", async () => {
    fake.log("project: new-untitled finished"); // the command before
    fake.send("/project/open");
    fake.send("/project/close", "GET");
    fake.log("project: open finished");
  }).then(() => (over = true));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(over, false);
  const { request, answer } = fake.send("/project/close");
  answer(204);
  fake.emit("requestfailed", request); // Chromium, for an answer without a body
  fake.log("project: save finished (saved)");
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(over, false);
  fake.log("project: close-discard finished");
  await waiting;
  assert.equal(fake.eventNames().length, 0, "it stops listening");
});

test("a refused switch fails at once with the request and the status", async () => {
  const fake = new FakePage();
  await assert.rejects(
    projectSwitch(fake.page, "open", async () => fake.send("/project/open").answer(409)),
    /the core refused POST \/project\/open: 409/,
  );
});

test("a wait that does not end says which request it was for and what was missing", async () => {
  const fake = new FakePage();
  const failsWith = (act: () => Promise<unknown>, message: RegExp) =>
    assert.rejects(projectSwitch(fake.page, "untitled", act, 20), message);
  await failsWith(async () => {}, /waited 20 ms for POST \/project\/untitled: the page did not send it/);
  await failsWith(async () => fake.send("/project/untitled"), /POST \/project\/untitled: no answer came, and the page did not say/);
  await failsWith(async () => fake.send("/project/untitled").answer(200), /POST \/project\/untitled: the answer was 200, and the page did not say/);
  assert.equal(fake.eventNames().length, 0, "it stops listening");
});
