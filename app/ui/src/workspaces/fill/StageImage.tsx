import { type CSSProperties, useCallback } from "react";
import { useCoreClient } from "../../core/CoreContext.tsx";
import { thumbDeviceWidth } from "../arrange/grid.ts";
import type { ImageSource } from "./model.ts";

export type { ImageSource } from "./model.ts";

export interface StageImageProps {
  source: ImageSource;
  cssWidth: number;
  maxTier: 128 | 256 | 512 | 1024;
  alt?: string;
  className?: string;
  style?: CSSProperties;
}

/**
 * Size-aware image for Fill workspace strips and compare panes: requests at most `maxTier` device
 * pixels (never the full original) and clears `src` on unmount to release decoded GPU memory.
 */
export function StageImage({ source, cssWidth, maxTier, alt = "", className = "thumb", style }: StageImageProps) {
  const client = useCoreClient();
  const dpr = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
  const width = Math.min(maxTier, thumbDeviceWidth(cssWidth, dpr));
  const src =
    source.kind === "cut"
      ? client.imageUrl(source.cutId, width, { derived: Boolean(source.derived) })
      : client.fileUrl(source.relPath, width);
  const release = useCallback((img: HTMLImageElement | null) => () => img?.removeAttribute("src"), []);
  return <img className={className} style={style} src={src} alt={alt} draggable={false} decoding="async" ref={release} />;
}
