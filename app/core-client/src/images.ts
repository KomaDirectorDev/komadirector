/**
 * Image URLs. The UI builds every image URL here (app/AGENTS.md, shell boundary rule 8).
 *
 * Widths are device pixels (CSS width × devicePixelRatio). They are snapped up to the core's
 * thumbnail tiers so the same picture at nearby sizes shares one URL (and one cache entry).
 * The token is in the query because `<img>` cannot send headers.
 */

/** The core's thumbnail widths (`core/src/komadirector/images.py`). */
export const WIDTH_TIERS = [128, 256, 512, 1024, 2048] as const;

/** The tier the core will serve for `width`; 0 means the original. */
export function widthTier(width: number): number {
  if (!Number.isFinite(width) || width <= 0) {
    return 0;
  }
  return WIDTH_TIERS.find((tier) => tier >= width) ?? 0; // wider than the largest tier: the original
}

export interface ImageUrlOptions {
  /** Show the cut's derived image (preprocessing result) when it has one. */
  derived?: boolean;
}

export interface ImageUrls {
  /** URL of a cut's image at `width` device pixels (0: the original). */
  imageUrl(cutId: string, width: number, options?: ImageUrlOptions): string;
  /** URL of a project file (`cuts/`, `derived/`, `gaps/`, `runs/`) at `width` device pixels. */
  fileUrl(relPath: string, width: number): string;
  /** URL of a motion clip under `runs/` or `gaps/` (GIF, WebP, MP4, WebM), sent as it is. */
  clipUrl(relPath: string): string;
}

export function imageUrls(baseUrl: string, token: string): ImageUrls {
  const base = baseUrl.replace(/\/+$/, "");
  const query = (width: number, extra: Record<string, string> = {}): string => {
    const params = new URLSearchParams({ w: String(widthTier(width)), ...extra, token });
    return params.toString();
  };
  return {
    imageUrl(cutId, width, options = {}) {
      const extra: Record<string, string> = options.derived ? { derived: "true" } : {};
      return `${base}/img/cut/${encodeURIComponent(cutId)}?${query(width, extra)}`;
    },
    fileUrl(relPath, width) {
      const path = relPath.split("/").map(encodeURIComponent).join("/");
      return `${base}/img/file/${path}?${query(width)}`;
    },
    clipUrl(relPath) {
      const path = relPath.split("/").map(encodeURIComponent).join("/");
      return `${base}/clip/file/${path}?${new URLSearchParams({ token }).toString()}`;
    },
  };
}
