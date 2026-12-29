import createClient, { type Client } from "openapi-fetch";

import { CoreError } from "./errors.ts";
import { type CoreEvent, type SubscribeOptions, subscribe } from "./events.ts";
import { API_VERSION, type paths } from "./generated/core-api.ts";
import { type ImageUrls, imageUrls } from "./images.ts";

/** Where the core listens; the shell hands it to the UI (shell contract). */
export interface CoreEndpoint {
  baseUrl: string;
  token: string;
}

export interface CoreClient extends ImageUrls {
  /** Typed requests: `await call(client.api.GET("/plugins/{plugin_id}", { params: { path: { plugin_id } } }))`. */
  readonly api: Client<paths>;
  readonly endpoint: CoreEndpoint;
  /** Subscribe to core events; returns the unsubscribe function. */
  events(onEvent: (event: CoreEvent) => void, options?: SubscribeOptions): () => void;
  /** Fail with a clear error when the running core speaks another API version. */
  checkCompatible(): Promise<void>;
}

export function createCoreClient(endpoint: CoreEndpoint, fetchImpl?: typeof fetch): CoreClient {
  const api = createClient<paths>({
    baseUrl: endpoint.baseUrl.replace(/\/+$/, ""),
    ...(fetchImpl ? { fetch: fetchImpl } : {}),
  });
  api.use({
    onRequest({ request }) {
      request.headers.set("Authorization", `Bearer ${endpoint.token}`);
      return request;
    },
  });
  const client: CoreClient = {
    api,
    endpoint,
    ...imageUrls(endpoint.baseUrl, endpoint.token),
    events: (onEvent, options) => subscribe(endpoint.baseUrl, endpoint.token, onEvent, options),
    async checkCompatible() {
      const health = await call(api.GET("/health"));
      if (health.apiVersion !== API_VERSION) {
        throw new CoreError(
          "IncompatibleCore",
          `the core speaks API version ${health.apiVersion}, this UI was built for ${API_VERSION}`,
          0,
        );
      }
    },
  };
  return client;
}

/** Response header carrying a non-fatal project lifecycle warning (e.g. an untitled project kept on discard). */
export const PROJECT_WARNING_HEADER = "X-Project-Warning";

type Answer<D> = { data?: D; error?: unknown; response: Response };

/**
 * Await a request and return both its parsed data and raw HTTP response, or throw a `CoreError`.
 */
export async function callWithResponse<D>(pending: Promise<Answer<D>>): Promise<{ data: D; response: Response }> {
  let answer: Answer<D>;
  try {
    answer = await pending;
  } catch (e) {
    throw new CoreError("NetworkError", e instanceof Error ? e.message : String(e), 0);
  }
  if (!answer.response.ok) {
    throw CoreError.fromBody(answer.response.status, answer.error);
  }
  return { data: answer.data as D, response: answer.response };
}

/**
 * Await a request and return its data, or throw a `CoreError` (also when the core is unreachable).
 */
export async function call<D>(pending: Promise<Answer<D>>): Promise<D> {
  return (await callWithResponse(pending)).data;
}
