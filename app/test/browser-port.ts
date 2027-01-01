/**
 * Free ports for the servers that tests start and a browser opens.
 *
 * Browsers, and Node's `fetch`, refuse to connect to some ports. The system gives them like any other free port; a
 * page opened there fails with `ERR_UNSAFE_PORT` in Chromium and never answers in WebKit.
 */
import { readFileSync } from "node:fs";
import { Server as HttpServer } from "node:http";
import type { AddressInfo, Server } from "node:net";
import path from "node:path";

/** How many ports the system is asked for, as in the core. */
export const MAX_PORT_TRIES = 20;

let refused: ReadonlySet<number> | undefined;

/**
 * The ports that browsers refuse, read from the core's source (`BAD_PORTS` in `ports.py`), the only copy of the list.
 *
 * @returns The refused ports.
 * @throws When the list cannot be read or does not have the expected form.
 */
export function refusedPorts(): ReadonlySet<number> {
  if (refused) return refused;
  const source = readFileSync(path.resolve(import.meta.dirname, "../../core/src/komadirector/ports.py"), "utf8");
  // The whole statement, and the only one: a part of a changed list would leave ports out without a word.
  const list = /^BAD_PORTS = frozenset\(\{\s*(\d+(?:,\s*\d+)*),?\s*\}\)$/m.exec(source)?.[1];
  if (!list || source.match(/^BAD_PORTS\b/gm)?.length !== 1) throw new Error("BAD_PORTS in the core's ports.py is not one plain set of numbers");
  refused = new Set(list.split(",").map(Number));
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
 * @throws When the system gives a refused port `MAX_PORT_TRIES` times, and what reading the list, `start`, `portOf` or
 * `close` throws. Every started server was told to close then.
 */
export async function startOnBrowserPort<T>(start: () => Promise<T>, portOf: (server: T) => number, close: (server: T) => Promise<void>): Promise<T> {
  const ports = refusedPorts(); // before a server is open
  const open: T[] = [];
  const closeAll = async () => {
    const results = await Promise.allSettled(open.splice(0).map(async (server) => close(server)));
    const failed = results.find((result) => result.status === "rejected");
    if (failed) throw failed.reason;
  };
  let accepted: T | undefined;
  try {
    while (accepted === undefined && open.length < MAX_PORT_TRIES) {
      const server = await start();
      open.push(server);
      const port = portOf(server);
      if (ports.has(port)) console.log(`startOnBrowserPort: the system gave port ${port}, which browsers refuse: asking for another`);
      else accepted = open.pop();
    }
  } catch (error) {
    await closeAll().catch((e) => console.warn(`startOnBrowserPort: cleanup failed: ${String(e)}`));
    throw error;
  }
  try {
    await closeAll();
  } catch (error) {
    if (accepted !== undefined) await close(accepted).catch((e) => console.warn(`startOnBrowserPort: cleanup failed: ${String(e)}`));
    throw error;
  }
  if (accepted !== undefined) return accepted;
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
    (unused) => new Promise((resolve) => {
      unused.close(() => resolve());
      if (unused instanceof HttpServer) unused.closeAllConnections();
    }),
  );
  return { server, origin: `http://127.0.0.1:${portOf(server)}` };
}
