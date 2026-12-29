import { type ConnectionState, type CoreClient, call, createCoreClient } from "@komadirector/core-client";
import { useCallback, useEffect, useRef, useState } from "react";
import { type CoreStatus, getShell } from "../shell/index.ts";
import { uiLog } from "../shell/log.ts";
import { coreKey } from "./coreLaunch.ts";
import { checkHealthWithRetry } from "./healthRetry.ts";

const log = uiLog("core/useCore");

/** Live connection to the core sidecar managed by the shell. */
export interface CoreConnection {
  /** The core as the shell reports it. */
  status: CoreStatus | null;
  /** A client for the current endpoint while the core is ready. */
  client: CoreClient | null;
  /** The core's `/health` answer for the current endpoint, or the error reaching it. */
  health: { apiVersion: string } | { error: string } | null;
  /** State of the core WebSocket event stream. */
  events: ConnectionState | null;
  /** Re-queries shell status and retries `/health` for the current endpoint. */
  reconnect: () => void;
}

/**
 * Follows the core through the shell: a new client for every launch (each has its own port and
 * token), a health check with bounded retry for transient failures, and the event connection. One client is one
 * launch of the core (`coreKey`): it stays while the event connection comes and goes.
 * A reload after a renderer crash starts over from `core.status`, since all state lives in the core.
 */
export function useCore(): CoreConnection {
  const [status, setStatus] = useState<CoreStatus | null>(null);
  const [client, setClient] = useState<CoreClient | null>(null);
  const [health, setHealth] = useState<CoreConnection["health"]>(null);
  const [events, setEvents] = useState<ConnectionState | null>(null);
  const [attempt, setAttempt] = useState(0);
  /** How often no core was ready: the next one is another launch, even at the same address and with the same token. */
  const [gone, setGone] = useState(0);
  const statusSeq = useRef(0);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    const shell = getShell();
    const off = shell.listen("core.status", (next) => {
      statusSeq.current += 1;
      setStatus(next);
      // Counted, as "gone" and "ready" can come so close together that only the last one is drawn.
      if (next.state !== "ready") setGone((n) => n + 1);
    });
    const seq = statusSeq.current;
    void shell.invoke("core.status").then(
      (s) => {
        if (mounted.current && statusSeq.current === seq) setStatus(s);
      },
      (error: unknown) => {
        log.warning("core.status-failed", { error, message: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => {
      mounted.current = false;
      off();
    };
  }, []);

  const reconnect = useCallback(() => {
    log.info("core.reconnect-requested");
    setAttempt((n) => n + 1);
    const seq = statusSeq.current;
    void getShell()
      .invoke("core.status")
      .then(
        (s) => {
          if (mounted.current && statusSeq.current === seq) setStatus(s);
        },
        (error: unknown) => {
          log.warning("core.status-failed", { error, message: error instanceof Error ? error.message : String(error) });
        },
      );
  }, []);

  const token = status?.state === "ready" ? status.endpoint?.token : undefined;
  const baseUrl = status?.state === "ready" ? status.endpoint?.baseUrl : undefined;
  useEffect(() => {
    if (!token || !baseUrl) {
      setClient(null);
      setHealth(null);
      setEvents(null);
      return;
    }
    const next = createCoreClient({ baseUrl, token });
    console.info(`core: connecting (${coreKey(next)})`);
    setClient(next);
    setHealth(null);
    const controller = new AbortController();
    let live = true;
    let retries = 0;
    void checkHealthWithRetry(() => call(next.api.GET("/health", { signal: controller.signal })), {
      signal: controller.signal,
      onRetry(retryAttempt, delayMs, error) {
        retries = retryAttempt;
        log.warning("core.health-retrying", {
          error,
          message: `attempt ${retryAttempt}, retrying in ${delayMs}ms: ${error instanceof Error ? error.message : String(error)}`,
        });
      },
    }).then(
      (h) => {
        if (!live) return;
        if (retries > 0) log.info("core.health-recovered", { message: `succeeded after ${retries} retries` });
        setHealth({ apiVersion: h.apiVersion });
      },
      (e: unknown) => {
        if (!live || controller.signal.aborted) return;
        const message = e instanceof Error ? e.message : String(e);
        log.error("core.health-failed", { error: e, message });
        setHealth({ error: message });
      },
    );
    const unsubscribe = next.events(() => {}, { onState: (s) => live && setEvents(s) });
    return () => {
      live = false;
      controller.abort();
      unsubscribe();
    };
  }, [baseUrl, token, attempt, gone]);

  return { status, client, health, events, reconnect };
}
