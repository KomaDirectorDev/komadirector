import { useCallback } from "react";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { thumbDeviceWidth } from "./grid.ts";

/**
 * A cut's thumbnail at the size it is shown (device pixels, snapped to the core's tiers).
 * When the cell leaves the virtual window the `src` is removed, which cancels a pending request
 * and lets the browser drop the decoded image (app/AGENTS.md, memory invariants).
 */
export function Thumb({
  cutId,
  cssWidth,
  derived = false,
  revision,
}: {
  cutId: string;
  cssWidth: number;
  derived?: boolean;
  revision?: string | null | undefined;
}) {
  const client = useCoreClient();
  const src = client.imageUrl(cutId, thumbDeviceWidth(cssWidth, window.devicePixelRatio), { derived });
  // Stable, so React runs the cleanup only when the element goes away (not on every render,
  // which would remove a src that React does not set again).
  const release = useCallback((img: HTMLImageElement | null) => () => img?.removeAttribute("src"), []);
  return (
    <img
      key={derived ? (revision ?? "derived") : "source"}
      className="thumb"
      src={src}
      alt=""
      data-derived={derived ? "true" : "false"}
      draggable={false}
      decoding="async"
      ref={release}
    />
  );
}
