/**
 * What the komadirector://ui protocol serves: plain Node, no Electron, so it is unit-tested.
 *
 * - `resolveUiFile` maps a request URL to a regular file inside the UI folder, after following
 *   symlinks, or to null (served as 404): no directories, nothing outside, no other host.
 * - `UI_CSP` is sent with every response. Scripts only from the UI itself (no inline scripts, no
 *   eval); images, media and requests only to the UI and the local core (127.0.0.1, any port: the
 *   core's port is chosen at launch). Inline style attributes are allowed: React and the libraries
 *   it uses write them.
 */
import { realpathSync, statSync } from "node:fs";
import path from "node:path";

export const UI_HOST = "ui";

const CORE = "http://127.0.0.1:*";

export const UI_CSP = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  `img-src 'self' ${CORE} blob: data:`,
  `media-src 'self' ${CORE} blob:`,
  `connect-src 'self' ${CORE} ws://127.0.0.1:*`,
  "font-src 'self'",
  "object-src 'none'",
  "base-uri 'none'",
  "form-action 'none'",
  "frame-ancestors 'none'",
].join("; ");

/** The file to serve for `requestUrl`, or null. `distDir` must exist. */
export function resolveUiFile(distDir: string, requestUrl: string): string | null {
  let relative: string;
  try {
    const url = new URL(requestUrl);
    if (url.host !== UI_HOST) return null;
    relative = decodeURIComponent(url.pathname).replace(/^\/+/, "") || "index.html";
  } catch {
    return null; // malformed URL or percent-encoding
  }
  if (relative.includes("\0")) return null;
  try {
    const root = realpathSync(distDir);
    const file = realpathSync(path.resolve(root, relative));
    if (!file.startsWith(root + path.sep)) return null;
    return statSync(file).isFile() ? file : null;
  } catch {
    return null; // missing, or a broken link
  }
}
