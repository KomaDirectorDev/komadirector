/**
 * Which part of the window a file drop landed on. The shell reports dropped files for the whole window
 * (`file.drop`, with paths only it can read); a panel that takes drops itself marks the DOM drop, which
 * reaches it before the shell's window listener, so other listeners can leave that drop alone.
 */
export type DropZone = "assistant";

/** A mark older than this belongs to an earlier drop. */
const FRESH_MS = 1000;

let last: { zone: DropZone; at: number } | null = null;

export function markDropZone(zone: DropZone): void {
  last = { zone, at: Date.now() };
}

/** The zone the latest drop landed on, or null for the window itself. */
export function currentDropZone(): DropZone | null {
  return last !== null && Date.now() - last.at < FRESH_MS ? last.zone : null;
}
