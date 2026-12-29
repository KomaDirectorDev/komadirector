/** Turns dropped or chosen paths into core import requests (FR-1). */
export const IMAGE_EXTENSIONS = ["png", "jpg", "jpeg", "webp"] as const;

export type ImportRequest = { files: string[] } | { folder: string } | { zip: string } | { storyboard: string };

const extension = (p: string): string => /\.([^.\\/]+)$/.exec(p)?.[1]?.toLowerCase() ?? "";

/**
 * Images become one `files` import (in the given order); each zip, each `.json` (a pipeline
 * `storyboard.json`, FR-5) and each other path (taken as a folder) is its own import. Order of the requests follows the first appearance of each kind.
 */
export function importRequests(paths: readonly string[]): ImportRequest[] {
  const requests: ImportRequest[] = [];
  let files: string[] | null = null;
  for (const p of paths) {
    const ext = extension(p);
    if ((IMAGE_EXTENSIONS as readonly string[]).includes(ext)) {
      if (!files) {
        files = [];
        requests.push({ files });
      }
      files.push(p);
    } else if (ext === "zip") {
      requests.push({ zip: p });
    } else if (ext === "json") {
      requests.push({ storyboard: p });
    } else {
      requests.push({ folder: p });
    }
  }
  return requests;
}
