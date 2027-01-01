// Proves why tests send a held request on with `fetchRoute` (app/test/fetch-route.ts) and not with `route.fetch()`.
// The server here closes a kept connection just as the second request arrives on it, as the core can after 5 s without
// one: `route.fetch()` fails, `fetchRoute` does not. It needs neither the app nor a core.
import assert from "node:assert/strict";
import { type AddressInfo, type Server, type Socket, createServer } from "node:net";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page, Route } from "playwright-core";
import { BROWSERS, browserNames, fetchRoute, unrouteAndWait } from "./harness.ts";

const answer = (more: string) => `HTTP/1.1 200 OK\r\ncontent-type: text/plain\r\ncontent-length: 2\r\n${more}\r\nok`;
const BODY = "text of the message";

for (const name of browserNames) {
  describe(`sending a held request on (${name})`, { concurrency: 1 }, () => {
    let server: Server;
    let browser: Browser;
    let page: Page;
    let origin: string;
    /** Requests a connection answers before it is closed at the next one. */
    let answers = 1;
    let connections = 0;
    /** Sent instead of the usual answer. */
    let special: string | null = null;
    const open = new Set<Socket>();

    before(async () => {
      server = createServer((socket) => {
        connections += 1;
        open.add(socket);
        socket.on("close", () => open.delete(socket));
        socket.on("error", () => undefined); // the other side may close first
        let left = answers;
        let received = "";
        socket.on("data", (chunk) => {
          received += chunk.toString("latin1");
          if (left === 0) return void socket.destroy();
          if (!received.endsWith(BODY)) return; // the headers and the body can come apart
          const last = /\r\nconnection: close\r\n/i.test(received); // then a server says so too and closes, as the core does
          received = "";
          left -= 1;
          if (special !== null) socket.end(special);
          else if (last) socket.end(answer("connection: close\r\n"));
          else socket.write(answer(""));
        });
      });
      await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
      origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
      browser = await BROWSERS[name]!.launch();
    });
    afterEach(async () => {
      await unrouteAndWait(page);
      await page?.context().close();
    });
    after(async () => {
      await browser?.close();
      for (const socket of open) socket.destroy();
      await new Promise((resolve) => server.close(resolve));
    });

    /** Posts twice from a page whose requests go on through `send`; returns the errors of `send`. */
    async function twoPosts(send: (route: Route) => ReturnType<Route["fetch"]>): Promise<string[]> {
      connections = 0;
      page = await (await browser.newContext()).newPage();
      await page.route(`${origin}/`, (route) => route.fulfill({ contentType: "text/html", body: "<title>held</title>" }));
      const errors: string[] = [];
      await page.route("**/message*", async (route) => {
        try {
          await route.fulfill({ response: await send(route) });
        } catch (error) {
          errors.push(String(error));
          await route.abort();
        }
      });
      await page.goto(`${origin}/`);
      for (let i = 0; i < 2; i++) {
        await page.evaluate((body) => fetch("/message?token=not-for-the-log", { method: "POST", body }).then((r) => r.text(), () => "failed"), BODY);
      }
      return errors;
    }

    test("route.fetch() fails on a kept connection that the server closes", async () => {
      answers = 1;
      // eslint-disable-next-line no-restricted-syntax -- this shows what the rule prevents
      const errors = await twoPosts((route) => route.fetch());
      assert.equal(errors.length, 1);
      assert.match(errors[0]!, /socket hang up|ECONNRESET/);
      assert.equal(connections, 1, "the second request went out on the kept connection");
    });

    test("fetchRoute uses no connection twice", async () => {
      answers = 1;
      assert.deepEqual(await twoPosts((route) => fetchRoute(route)), []);
      assert.equal(connections, 2);
    });

    test("fetchRoute logs a failure with method, path and time only, and does not send again", async (t) => {
      answers = 0;
      const warn = t.mock.method(console, "warn", () => undefined);
      const errors = await twoPosts((route) => fetchRoute(route));
      assert.equal(errors.length, 2);
      assert.equal(connections, 2, "one connection for each request");
      const lines = warn.mock.calls.map((c) => String(c.arguments[0]));
      assert.equal(lines.length, 2);
      for (const line of lines) {
        assert.match(line, /^fetchRoute: POST \/message failed at \d{4}-\d\d-\d\dT[\d:.]+Z after \d+ ms: (socket hang up|ECONNRESET|ECONNABORTED)$/);
        assert.ok(!line.includes("token") && !line.includes(BODY));
      }
    });

    test("fetchRoute logs nothing of an answer that the error quotes; the error itself stays whole", async (t) => {
      answers = 1;
      special = "HTTP/1.1 302 Found\r\nlocation: http://[private-path?key=private-value\r\ncontent-length: 0\r\nconnection: close\r\n\r\n";
      t.after(() => { special = null; });
      const warn = t.mock.method(console, "warn", () => undefined);
      const errors = await twoPosts((route) => fetchRoute(route));
      assert.equal(errors.length, 2);
      for (const error of errors) assert.match(error, /private-path\?key=private-value/);
      const lines = warn.mock.calls.map((c) => String(c.arguments[0]));
      assert.equal(lines.length, 2);
      for (const line of lines) assert.match(line, /^fetchRoute: POST \/message failed at \S+ after \d+ ms: other$/);
    });
  });
}
