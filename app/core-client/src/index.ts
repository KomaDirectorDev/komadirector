/**
 * Typed client for the KomaDirector core API.
 *
 * Request and response types are generated from `core/openapi.json` (`npm run generate` in app/).
 * The UI talks to the core only through this package and builds image URLs only with
 * `imageUrl` / `fileUrl` (app/AGENTS.md, shell boundary rule 8).
 */
export { type CoreClient, type CoreEndpoint, PROJECT_WARNING_HEADER, call, callWithResponse, createCoreClient } from "./client.ts";
export { CoreError } from "./errors.ts";
export { type ConnectionState, type CoreEvent, type FromOpening, type SubscribeOptions, subscribe } from "./events.ts";
export { API_VERSION, type components, type operations, type paths } from "./generated/core-api.ts";
export { type ImageUrlOptions, type ImageUrls, WIDTH_TIERS, imageUrls, widthTier } from "./images.ts";

import type { components } from "./generated/core-api.ts";

/** Shorthand for the core's schemas, e.g. `Schema<"JobView">`. */
export type Schema<Name extends keyof components["schemas"]> = components["schemas"][Name];
