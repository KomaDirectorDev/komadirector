/**
 * The shell's hand-over of stored secrets to the core, shared by every TypeScript shell.
 * Browser-safe (only `fetch`), so the mock shell uses it too; a Rust shell does the same request.
 */
import { type CoreEndpoint, SecretName, type SecretsStatus } from "./schema.ts";

/**
 * Sends the shell's current secrets to the core (`PUT /runtime/env`, held in memory only there).
 * Every known name is sent: a stored value as a string, any other as `null`, so a cleared secret
 * also leaves the core. A real environment variable of the core still wins (the core applies the
 * precedence). Neither the request nor an error message carries a value.
 */
export async function handOverSecrets(
  endpoint: CoreEndpoint,
  values: Partial<Record<SecretName, string>>,
  fetchImpl: typeof fetch = fetch,
): Promise<void> {
  const body: Record<string, string | null> = {};
  for (const name of SecretName.options) body[name] = values[name] ?? null;
  let response: Response;
  try {
    response = await fetchImpl(`${endpoint.baseUrl}/runtime/env`, {
      method: "PUT",
      headers: { Authorization: `Bearer ${endpoint.token}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    throw new Error("could not reach the core to hand over the stored secrets");
  }
  // The core's answer is the connection status; it never holds a value, but nothing reads it here.
  await response.body?.cancel();
  if (!response.ok) throw new Error(`the core refused the stored secrets (HTTP ${response.status})`);
}

/** The status every shell reports: which secrets are stored, never their values. */
export function secretsStatus(available: boolean, stored: Iterable<SecretName>): SecretsStatus {
  const set = new Set(stored);
  const secrets = Object.fromEntries(SecretName.options.map((n) => [n, { set: set.has(n) }])) as SecretsStatus["secrets"];
  return { available, secrets };
}

type SecretValues = Partial<Record<SecretName, string>>;

/** How long after a store that could not be read the hand-over to a new core is tried again. */
const LATER_MS = 5_000;

/**
 * Keeps the core in step with a shell's secret store: `coreReady` once a core is up (before the shell
 * reports it ready), `coreGone` when it stops, `sync` after every change. Hand-overs run one at a
 * time and each reads the store when it runs, so the last one always carries the latest values.
 *
 * A store that cannot be read (`values` rejects) is not an empty one: nothing is sent then, so no
 * secret is taken from the core, and a core that started meanwhile gets them as soon as it can be read.
 * Reading may take a while, so every hand-over belongs to the launch it was asked for and is dropped when that
 * core is gone or replaced by the time it would be sent; the next core is served by its own `coreReady`.
 */
export class SecretsHandOver {
  /** The running core; a new object for each launch, also at the same address. */
  private launch: { endpoint: CoreEndpoint } | null = null;
  private queue: Promise<void> = Promise.resolve();
  private readonly values: () => SecretValues | Promise<SecretValues>;
  private readonly fetchImpl: typeof fetch | undefined;
  private readonly later: (action: () => void, ms: number) => void;

  /** `later` runs an action after a time (`setTimeout`); tests pass their own. */
  constructor(
    values: () => SecretValues | Promise<SecretValues>,
    fetchImpl?: typeof fetch,
    later: (action: () => void, ms: number) => void = (action, ms) => { setTimeout(action, ms); },
  ) {
    this.values = values;
    this.fetchImpl = fetchImpl;
    this.later = later;
  }

  /** Hands the secrets to a core that just started. Never throws: the core runs without them. */
  async coreReady(endpoint: CoreEndpoint): Promise<void> {
    this.launch = { endpoint };
    await this.first(this.launch, true);
  }

  private async first(launch: { endpoint: CoreEndpoint }, report: boolean): Promise<void> {
    let values: SecretValues;
    try {
      values = await this.values();
    } catch {
      if (report) console.error("KomaDirector: the stored secrets cannot be read for now; the core gets them later");
      this.later(() => { if (this.launch === launch) void this.first(launch, false); }, LATER_MS);
      return;
    }
    if (this.launch !== launch) return;
    // A new core holds no handed-over secrets yet: with none stored there is nothing to send.
    if (Object.keys(values).length === 0) return;
    try {
      await this.sync();
    } catch (e) {
      console.error(`KomaDirector: ${e instanceof Error ? e.message : "the secret hand-over failed"}`);
    }
  }

  /** The core ended: what was asked for it and is not sent yet is dropped. */
  coreGone(): void {
    this.launch = null;
  }

  /** Hands the current secrets to the running core, if there is one; rejects when the core refuses. */
  sync(): Promise<void> {
    const launch = this.launch;
    const run = this.queue.then(async () => {
      if (launch === null || this.launch !== launch) return;
      const values = await this.values();
      if (this.launch === launch) await handOverSecrets(launch.endpoint, values, this.fetchImpl);
    });
    this.queue = run.catch(() => undefined);
    return run;
  }
}
