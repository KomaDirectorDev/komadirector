/**
 * Free ports for the servers that tests start and a browser opens.
 *
 * Browsers, and Node's `fetch`, refuse to connect to some ports. The system gives them like any other free port; a
 * page opened there fails with `ERR_UNSAFE_PORT` in Chromium and never answers in WebKit.
 */
import { readFileSync } from "node:fs";
import type { AddressInfo, Server } from "node:net";
import path from "node:path";

/** How many ports the system is asked for, as in the core. */
export const MAX_PORT_TRIES = 20;

let refused: ReadonlySet<number> | undefined;

/**
 * The ports that browsers refuse, read from the core's source (`BAD_PORTS` in `ports.py`), the only copy of the list.
 *
 * @returns The refused ports.
 * @throws When the list is not where it is expected.
 */
export function refusedPorts(): ReadonlySet<number> {
  if (refused) return refused;
  const source = readFileSync(path.resolve(import.meta.dirname, "../../core/src/komadirector/ports.py"), "utf8");
  const list = /^BAD_PORTS = frozenset\(\{([\d,\s]+)\}\)/m.exec(source)?.[1];
  if (!list) throw new Error("BAD_PORTS was not found in the core's ports.py");
  refused = new Set(list.split(",").map((port) => port.trim()).filter(Boolean).map(Number));
  return refused;
}

/**
 * Starts a server on a port of the system's choice that browsers accept.
 *
 * A server on a refused port stays open while the next one starts, so that the system cannot give the same port again.
 *
 * @param start - Starts a new server on port 0 each time.
 * @param portOf - The port a started server got.
 * @param close - Closes a server that is not used.
 * @returns The started server.
 * @throws When the system gives a refused port `MAX_PORT_TRIES` times, and what `start` throws.
 */
export async function startOnBrowserPort<T>(start: () => Promise<T>, portOf: (server: T) => number, close: (server: T) => Promise<void>): Promise<T> {
  const held: T[] = [];
  try {
    while (held.length < MAX_PORT_TRIES) {
      const server = await start();
      const port = portOf(server);
      if (!refusedPorts().has(port)) return server;
      console.log(`startOnBrowserPort: the system gave port ${port}, which browsers refuse: asking for another`);
      held.push(server);
    }
  } finally {
    await Promise.all(held.map(close));
  }
  throw new Error(`the system gave no port that browsers accept in ${MAX_PORT_TRIES} tries`);
}

/**
 * Listens on a free port of 127.0.0.1 that browsers accept.
 *
 * @param newServer - Makes the server; called again when the system gives a port that browsers refuse.
 * @returns The listening server and its address for a browser.
 * @throws As `startOnBrowserPort`.
 */
export async function listenForBrowser<S extends Server>(newServer: () => S): Promise<{ server: S; origin: string }> {
  const portOf = (server: S) => (server.address() as AddressInfo).port;
  const server = await startOnBrowserPort(
    () => new Promise<S>((resolve, reject) => {
      const made = newServer();
      made.once("error", reject);
      made.listen(0, "127.0.0.1", () => {
        made.off("error", reject);
        resolve(made);
      });
    }),
    portOf,
    (unused) => new Promise((resolve) => unused.close(() => resolve())),
  );
  return { server, origin: `http://127.0.0.1:${portOf(server)}` };
}
