/**
 * Test clients that name the project opening, for end-to-end tests that drive the core directly beside
 * the UI (docs/design/project-opening.md, strict W).
 *
 * The core refuses a change that names no opening (428). The app's own clients capture the opening when
 * the user acts; a test that sets up state through the API acts on whatever is open, so this client reads
 * the open project's opening right before each change and names it. It never stands in for the UI's own
 * capture: tests of a late or stale change name the opening they mean with `openingHeader`.
 */
import { type CoreClient, createCoreClient } from "@komadirector/core-client";

type Endpoint = Parameters<typeof createCoreClient>[0];

/** The header a change made for `opening` carries (`none`: no project was open). */
export function openingHeader(opening: string): { "X-Project-Opening": string } {
  return { "X-Project-Opening": opening };
}

/** The opening the core has open now (`none` when no project is open). */
export async function currentOpening(endpoint: Endpoint): Promise<string> {
  const response = await fetch(`${endpoint.baseUrl.replace(/\/+$/, "")}/project`, {
    headers: { Authorization: `Bearer ${endpoint.token}` },
  });
  const header = response.headers.get("X-Project-Opening");
  if (header) return header;
  if (!response.ok) return "none";
  return ((await response.json()) as { opening: string }).opening;
}

/**
 * A core client whose changes name the opening open when they go out, unless the request names one
 * itself. Reads are sent as they are.
 */
export function followingClient(endpoint: Endpoint): CoreClient {
  const client = createCoreClient(endpoint);
  client.api.use({
    async onRequest({ request }) {
      if (request.method === "GET" || request.method === "HEAD") return request;
      if (request.headers.has("X-Project-Opening") || request.headers.has("X-Project-Session")) return request;
      request.headers.set("X-Project-Opening", await currentOpening(endpoint));
      return request;
    },
  });
  return client;
}
