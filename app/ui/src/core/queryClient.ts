/**
 * TanStack Query client for the UI. The core runs on loopback (`127.0.0.1`) and pushes change events over
 * its local WebSocket, so the browser's network state does not pause requests to it (`networkMode: "always"`),
 * and polling, refetch-on-focus, and refetch-on-reconnect are disabled.
 */
import { type InvalidateOptions, type InvalidateQueryFilters, type Query, QueryCache, QueryClient, type QueryClientConfig, type QueryKey } from "@tanstack/react-query";

/**
 * A `QueryClient` that loses no invalidation made during a query's first read.
 *
 * TanStack Query replaces a read on its way only once the query has data. Before that, an invalidation joins the
 * read, whose answer the core may have made before the change, and storing that answer clears the invalidation: the
 * change stayed off screen until the next one. Such a query is noted here and read once more after its first read
 * has ended. Not at once: changes can come in a row, and each would replace the read before it was answered.
 * This ends: after an answer the query has data, so later invalidations replace the read; after a failure the note
 * is used up.
 */
class CoreQueryClient extends QueryClient {
  /** Queries invalidated while their first read was on its way. */
  private readonly missed = new WeakSet<object>();

  constructor(config: QueryClientConfig) {
    const ended = (query: Query<unknown, unknown, unknown>) => this.readMissed(query);
    super({
      ...config,
      queryCache: new QueryCache({
        onSuccess: (_data, query) => ended(query),
        onError: (_error, query) => ended(query),
      }),
    });
  }

  /** Invalidates as TanStack Query does, and notes the queries whose first read is still on its way. */
  override invalidateQueries<TTaggedQueryKey extends QueryKey = QueryKey>(
    filters?: InvalidateQueryFilters<TTaggedQueryKey>,
    options?: InvalidateOptions,
  ): Promise<void> {
    for (const query of this.getQueryCache().findAll(filters)) {
      if (query.state.data === undefined && query.state.fetchStatus !== "idle") this.missed.add(query);
    }
    return super.invalidateQueries(filters, options);
  }

  /** Reads a noted query again, unless something else already does since its answer was stored. */
  private readMissed(query: Query<unknown, unknown, unknown>): void {
    if (!this.missed.delete(query) || query.state.fetchStatus !== "idle") return;
    console.info(`${String(query.queryKey[2] ?? "query")}: changed during its first read; reading again`);
    void this.invalidateQueries({ queryKey: query.queryKey, exact: true });
  }
}

/**
 * Builds the UI's `QueryClient` with local-core defaults: queries and mutations run regardless of browser
 * online state (`networkMode: "always"`), and `refetchOnReconnect` is `false` so coming back online does
 * not refetch or replay requests against the local core. An invalidation during a first read is kept
 * (`CoreQueryClient`).
 */
export function createAppQueryClient(): QueryClient {
  return new CoreQueryClient({
    defaultOptions: {
      queries: {
        networkMode: "always",
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        retry: 1,
        staleTime: Infinity,
      },
      mutations: {
        networkMode: "always",
      },
    },
  });
}
