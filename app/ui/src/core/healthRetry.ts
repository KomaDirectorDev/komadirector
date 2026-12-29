/** Bounded backoff schedule (ms) for retrying transient initial `/health` failures. */
export const HEALTH_RETRY_DELAYS_MS: readonly number[] = [200, 500, 1000];

/** Options for {@link checkHealthWithRetry}. */
export interface HealthRetryOptions {
  /** Delay before each automatic retry in milliseconds; its length caps total retries. */
  delaysMs?: readonly number[];
  /** Called before waiting for a retry (`attempt` is 1-based). */
  onRetry?: (attempt: number, delayMs: number, error: unknown) => void;
  /** Cancels any pending retry wait and stops further attempts. */
  signal?: AbortSignal;
  /** Wait implementation; defaults to a timer that honours `signal`. */
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>;
}

/** Recovery buttons available on the startup core gate screen. */
export interface CoreGateActions {
  /** Whether the manual Reconnect button should be shown. */
  canReconnect: boolean;
  /** Whether the Restart core button should be shown. */
  canRestart: boolean;
}

function abortError(): Error {
  const err = new Error("Health check aborted");
  err.name = "AbortError";
  return err;
}

/**
 * Whether a `/health` failure looks transient and worth retrying automatically: network/abort
 * failures (`status === 0` or an `Error` without an HTTP status), request timeouts (408), rate
 * limits (429), and 5xx responses. Client errors like 401/403/404 are not retried automatically.
 */
export function isTransientHealthError(error: unknown): boolean {
  if (typeof error === "object" && error !== null && "status" in error && typeof error.status === "number") {
    const { status } = error;
    return status === 0 || status === 408 || status === 429 || status >= 500;
  }
  return error instanceof Error;
}

/** Sleeps for `ms` milliseconds, rejecting immediately with an `AbortError` if `signal` aborts. */
export function waitWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.reject(abortError());
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(abortError());
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * Runs `probe` and retries transient failures with bounded backoff. Non-transient errors, aborted
 * signals, and errors after the retry schedule is exhausted are rethrown as-is.
 */
export async function checkHealthWithRetry<T>(probe: () => Promise<T>, options: HealthRetryOptions = {}): Promise<T> {
  const delays = options.delaysMs ?? HEALTH_RETRY_DELAYS_MS;
  const sleep = options.sleep ?? waitWithSignal;
  const { signal, onRetry } = options;

  let attempt = 0;
  for (;;) {
    if (signal?.aborted) throw abortError();
    try {
      return await probe();
    } catch (error) {
      if (signal?.aborted) throw error;
      if (!isTransientHealthError(error) || attempt >= delays.length) throw error;
      const delayMs = delays[attempt]!;
      attempt += 1;
      onRetry?.(attempt, delayMs, error);
      await sleep(delayMs, signal);
    }
  }
}

/**
 * Decides which recovery buttons to offer on the startup gate screen: whenever `/health` has
 * failed, offer both Reconnect and Restart core even if the shell still reports `ready`; also
 * keep Restart core available whenever the shell reports `failed` or `stopped`.
 */
export function coreGateActions(state: string | null | undefined, healthError: string | null): CoreGateActions {
  const hasHealthError = Boolean(healthError);
  return {
    canReconnect: hasHealthError,
    canRestart: hasHealthError || state === "failed" || state === "stopped",
  };
}
