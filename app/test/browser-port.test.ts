// No test here depends on the free ports of the computer: a stand-in says which ports the system gives.
import assert from "node:assert/strict";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import { createServer, type AddressInfo, type Server } from "node:net";
import { type TestContext, describe, test } from "node:test";
import { MAX_PORT_TRIES, listenForBrowser, refusedPorts, startOnBrowserPort } from "./browser-port.ts";

/** A system that gives `ports` in this order, and what was done with them. */
function system(ports: number[]) {
  const done: string[] = [];
  return {
    done,
    start: async () => {
      const port = ports.shift();
      if (port === undefined) throw new Error("no port left");
      done.push(`open ${port}`);
      return { port };
    },
    portOf: (server: { port: number }) => server.port,
    close: async (server: { port: number }) => void done.push(`close ${server.port}`),
  };
}

/** A fresh copy of the helper that gets `source`, or an error, when it reads the core's `ports.py`. */
async function helperReading(t: TestContext, source: string | Error): Promise<typeof import("./browser-port.ts")> {
  const url = `./browser-port.ts?${encodeURIComponent(t.name)}`;
  const helper = (await import(url)) as typeof import("./browser-port.ts");
  const read = t.mock.method(fs, "readFileSync", () => {
    if (source instanceof Error) throw source;
    return source;
  });
  syncBuiltinESMExports();
  t.after(() => {
    read.mock.restore();
    syncBuiltinESMExports();
  });
  return helper;
}

describe("a port for a server that a browser opens", () => {
  test("the refused ports are the core's", () => {
    for (const port of [0, 1723, 6000, 6697, 10080]) assert.ok(refusedPorts().has(port), String(port));
    for (const port of [80, 1724, 5173, 8080, 50000]) assert.ok(!refusedPorts().has(port), String(port));
    assert.ok([...refusedPorts()].every((port) => Number.isInteger(port) && port >= 0 && port < 65536));
  });

  const LIST = "BAD_PORTS = frozenset({\n    1, 1723,\n    6000,\n})";
  test("the whole list is read", async (t) => {
    const helper = await helperReading(t, `import socket\n# fmt: off\n${LIST}\n# fmt: on\n`);
    assert.deepEqual([...helper.refusedPorts()], [1, 1723, 6000]);
  });

  for (const [change, source] of Object.entries({
    "a second set": `${LIST} | {12345}\n`,
    "a line that goes on": `${LIST} \\\n    | {12345}\n`,
    "a later change": `${LIST}\nBAD_PORTS |= {12345}\n`,
    "a name in the list": "BAD_PORTS = frozenset({1, X11, 6000})\n",
    "no list": "PORTS = frozenset({1})\n",
  })) {
    test(`a changed form of the list is an error: ${change}`, async (t) => {
      const helper = await helperReading(t, source);
      assert.throws(() => helper.refusedPorts(), /BAD_PORTS/);
    });
  }

  test("a list that cannot be read is an error before any server is started", async (t) => {
    const { done, start, portOf, close } = system([50000]);
    const helper = await helperReading(t, new Error("not readable"));
    await assert.rejects(helper.startOnBrowserPort(start, portOf, close), /not readable/);
    assert.deepEqual(done, []);
  });

  test("when a refused one cannot be closed, the others and the accepted one are closed and the error is passed on", async () => {
    const { done, start, portOf, close } = system([6000, 1723, 50000]);
    await assert.rejects(startOnBrowserPort(start, portOf, async (server) => {
      await close(server);
      if (server.port === 6000) throw new Error("close failed");
    }), /close failed/);
    assert.deepEqual(done, ["open 6000", "open 1723", "open 50000", "close 6000", "close 1723", "close 50000"]);
  });

  test("a server whose port cannot be read is closed", async () => {
    const { done, start, close } = system([50000]);
    await assert.rejects(startOnBrowserPort(start, () => { throw new Error("no port"); }, close), /no port/);
    assert.deepEqual(done, ["open 50000", "close 50000"]);
  });

  test("close gets the server and nothing else", async () => {
    const { start, portOf } = system([6000, 1723, 50000]);
    const calls: unknown[][] = [];
    await startOnBrowserPort(start, portOf, async (...args: unknown[]) => void calls.push(args));
    assert.deepEqual(calls, [[{ port: 6000 }], [{ port: 1723 }]]);
  });

  test("refused ports stay open until an accepted one is there, and are closed then", async () => {
    const { done, start, portOf, close } = system([6000, 1723, 50000, 50001]);
    assert.equal((await startOnBrowserPort(start, portOf, close)).port, 50000);
    assert.deepEqual(done, ["open 6000", "open 1723", "open 50000", "close 6000", "close 1723"]);
  });

  test("a system that gives only refused ports ends in an error, and nothing stays open", async () => {
    const { done, start, portOf, close } = system(Array(MAX_PORT_TRIES + 5).fill(6000));
    await assert.rejects(startOnBrowserPort(start, portOf, close), /no port that browsers accept in 20 tries/);
    assert.equal(done.filter((step) => step === "open 6000").length, MAX_PORT_TRIES);
    assert.equal(done.filter((step) => step === "close 6000").length, MAX_PORT_TRIES);
  });

  test("a start that fails closes the refused ones and passes its error on", async () => {
    const { done, start, portOf, close } = system([6000]);
    await assert.rejects(startOnBrowserPort(start, portOf, close), /no port left/);
    assert.deepEqual(done, ["open 6000", "close 6000"]);
  });

  test("a real server listens on the accepted port, and those before it are closed", async () => {
    const given = [6000, 1723, 50000];
    const made: Server[] = [];
    const { server, origin } = await listenForBrowser(() => {
      const one = createServer();
      const said = given.shift();
      const address = one.address.bind(one);
      if (said !== undefined) one.address = () => ({ ...(address() as AddressInfo), port: said });
      made.push(one);
      return one;
    });
    try {
      assert.deepEqual(made.map((one) => one.listening), [false, false, true]);
      assert.equal(server, made[2]);
      assert.equal(origin, "http://127.0.0.1:50000");
    } finally {
      server.close();
    }
  });

  test("a server that cannot listen passes its error on", async () => {
    await assert.rejects(listenForBrowser(() => {
      const one = createServer();
      one.listen = () => {
        setImmediate(() => one.emit("error", new Error("EACCES")));
        return one;
      };
      return one;
    }), /EACCES/);
  });
});
