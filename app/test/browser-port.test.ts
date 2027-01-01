// No test here depends on the free ports of the computer: a stand-in says which ports the system gives.
import assert from "node:assert/strict";
import { createServer, type AddressInfo, type Server } from "node:net";
import { describe, test } from "node:test";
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

describe("a port for a server that a browser opens", () => {
  test("the refused ports are the core's", () => {
    for (const port of [0, 1723, 6000, 6697, 10080]) assert.ok(refusedPorts().has(port), String(port));
    for (const port of [80, 1724, 5173, 8080, 50000]) assert.ok(!refusedPorts().has(port), String(port));
    assert.ok([...refusedPorts()].every((port) => Number.isInteger(port) && port >= 0 && port < 65536));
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
    const given = [6000, 1723];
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
      assert.equal(origin, `http://127.0.0.1:${(server.address() as AddressInfo).port}`);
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
