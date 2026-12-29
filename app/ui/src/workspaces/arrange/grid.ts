/**
 * Geometry and selection rules of the Arrange grid, kept free of React and the DOM so they can be
 * unit-tested and so drag and drop works for cells that are not rendered (virtual grid).
 */

export interface GridLayout {
  columns: number;
  /** Cell width and height (image plus caption), CSS pixels. */
  cellWidth: number;
  cellHeight: number;
  gap: number;
  padding: number;
}

/** Thumbnail sizes offered by the size control: CSS width of a cell. */
export const THUMB_SIZES = { small: 112, medium: 168, large: 248 } as const;
export type ThumbSize = keyof typeof THUMB_SIZES;
export const isThumbSize = (v: unknown): v is ThumbSize => typeof v === "string" && Object.hasOwn(THUMB_SIZES, v);

const THUMB_TIERS = [128, 256, 512, 1024, 2048] as const;

/**
 * Pick the smallest core thumbnail tier that is within `tolerance` of the raw device pixel width.
 * Prevents fractional-DPR rounding cliffs (e.g. 205px @ 1.25x = 256.25px jumping from 256 to 512).
 */
export function thumbDeviceWidth(cssWidth: number, dpr: number, tolerance = 1.15): number {
  const safeDpr = Number.isFinite(dpr) && dpr > 0 ? dpr : 1;
  const raw = cssWidth * safeDpr;
  for (const tier of THUMB_TIERS) {
    if (raw <= tier * tolerance) return tier;
  }
  return Math.ceil(raw);
}

/** Cuts are usually portrait panels; cells reserve a 2:3 box and the image is fitted inside. */
export const IMAGE_ASPECT = 1.5;
export const CAPTION_HEIGHT = 22;

export function layout(containerWidth: number, size: ThumbSize, gap = 12, padding = 12): GridLayout {
  const target = THUMB_SIZES[size];
  const usable = Math.max(0, containerWidth - 2 * padding);
  const columns = Math.max(1, Math.floor((usable + gap) / (target + gap)));
  // Stretch cells a little so the row fills the width.
  const cellWidth = Math.max(40, Math.floor((usable - gap * (columns - 1)) / columns));
  return { columns, cellWidth, cellHeight: Math.round(cellWidth * IMAGE_ASPECT) + CAPTION_HEIGHT, gap, padding };
}

export const rowCount = (count: number, g: GridLayout): number => Math.ceil(count / g.columns);
export const rowStride = (g: GridLayout): number => g.cellHeight + g.gap;

/**
 * Where a drop at content coordinates (x, y) lands: an index in the cut list *before* the move
 * (0..count), as the core's `/cuts/move` takes it. Left half of a cell → before it, right half → after.
 */
export function dropIndex(x: number, y: number, count: number, g: GridLayout): number {
  if (count === 0) return 0;
  const row = Math.max(0, Math.floor((y - g.padding + g.gap / 2) / rowStride(g)));
  const colFloat = (x - g.padding + g.gap / 2) / (g.cellWidth + g.gap);
  const col = Math.min(g.columns - 1, Math.max(0, Math.floor(colFloat)));
  const after = colFloat - col > 0.5 ? 1 : 0;
  return Math.min(count, Math.max(0, row * g.columns + col + after));
}

/** Content position of the drop line for an index: the left edge of the cell, or after the last one. */
export function dropLine(index: number, count: number, g: GridLayout): { x: number; y: number; height: number } {
  const atEnd = index >= count && count > 0;
  const i = atEnd ? count - 1 : index;
  const row = Math.floor(i / g.columns);
  const col = i % g.columns;
  const left = g.padding + col * (g.cellWidth + g.gap);
  const x = atEnd ? left + g.cellWidth + g.gap / 2 : left - g.gap / 2;
  return { x, y: g.padding + row * rowStride(g), height: g.cellHeight };
}

/**
 * The scroll position a released drag is measured with: the one the drop line on screen was worked out
 * with. The grid can have scrolled since, so a pointer that rests still lands at the line, while a pointer
 * that has moved on lands where it is, even when the line is a frame behind. The current position counts when
 * no line is shown, or when the cuts are no longer the ones the line was worked out for.
 */
export function releaseScrollTop(
  line: { index: number | null; order: readonly string[]; scrollTop: number } | null,
  order: readonly string[],
  current: number,
): number {
  if (!line || line.index === null) return current;
  const sameCuts = line.order.length === order.length && line.order.every((id, i) => id === order[i]);
  return sameCuts ? line.scrollTop : current;
}

/** Whether moving `ids` to `index` would change the order. */
export function changesOrder(order: readonly string[], ids: readonly string[], index: number): boolean {
  return moved(order, ids, index).some((id, i) => id !== order[i]);
}

export interface Selection {
  ids: ReadonlySet<string>;
  /** The cut a Shift-click range starts from. */
  anchor: string | null;
}

export const EMPTY_SELECTION: Selection = { ids: new Set(), anchor: null };

/** Click with the platform's modifiers: plain → only this; Mod → toggle; Shift → range from the anchor. */
export function select(
  current: Selection,
  order: readonly string[],
  id: string,
  modifiers: { toggle: boolean; range: boolean },
): Selection {
  if (modifiers.range && current.anchor !== null && order.includes(current.anchor)) {
    const a = order.indexOf(current.anchor);
    const b = order.indexOf(id);
    const range = order.slice(Math.min(a, b), Math.max(a, b) + 1);
    const ids = modifiers.toggle ? new Set([...current.ids, ...range]) : new Set(range);
    return { ids, anchor: current.anchor };
  }
  if (modifiers.toggle) {
    const ids = new Set(current.ids);
    if (ids.has(id)) ids.delete(id);
    else ids.add(id);
    return { ids, anchor: id };
  }
  return { ids: new Set([id]), anchor: id };
}

/** Drops ids that no longer exist (after a delete or a reload). */
export function prune(current: Selection, order: readonly string[]): Selection {
  const present = new Set(order);
  const ids = new Set([...current.ids].filter((id) => present.has(id)));
  if (ids.size === current.ids.size && (current.anchor === null || present.has(current.anchor))) return current;
  return { ids, anchor: current.anchor !== null && present.has(current.anchor) ? current.anchor : null };
}

/** The ids to drag: the selection in cut order if the dragged cut is selected, otherwise just that cut. */
export function dragged(order: readonly string[], selection: Selection, id: string): string[] {
  return selection.ids.has(id) ? order.filter((c) => selection.ids.has(c)) : [id];
}

/** The order after moving `ids` to `index` (an index before the move, as `/cuts/move` takes it). */
export function moved(order: readonly string[], ids: readonly string[], index: number): string[] {
  const moving = new Set(ids);
  const before = order.slice(0, index).filter((id) => !moving.has(id));
  const after = order.slice(index).filter((id) => !moving.has(id));
  return [...before, ...order.filter((id) => moving.has(id)), ...after];
}

/**
 * Keyboard reordering: the `/cuts/move` index that shifts the selected cuts `step` places
 * (negative: towards the start), as a drop at that place would. The selection moves as one block in
 * cut order, like a drag of it: towards the start its first cut lands `step` places earlier, towards
 * the end its last cut lands `step` places later, clamped to the list. Null when nothing would change.
 */
export function keyboardMoveIndex(order: readonly string[], ids: readonly string[], step: number): number | null {
  const moving = new Set(ids);
  const positions = order.flatMap((id, i) => (moving.has(id) ? [i] : []));
  if (positions.length === 0 || step === 0) return null;
  const rest = order.filter((id) => !moving.has(id));
  const start = step < 0 ? positions[0]! + step : positions[positions.length - 1]! + step - (positions.length - 1);
  const slot = Math.min(rest.length, Math.max(0, start));
  const index = slot < rest.length ? order.indexOf(rest[slot]!) : order.length;
  return changesOrder(order, ids, index) ? index : null;
}

/** Keyboard focus in the grid: the index `key` moves the active cut to, or null for other keys. */
export function navigate(key: string, current: number, count: number, columns: number): number | null {
  if (count === 0) return null;
  const at = (i: number) => Math.min(count - 1, Math.max(0, i));
  switch (key) {
    case "ArrowLeft":
      return at(current - 1);
    case "ArrowRight":
      return at(current + 1);
    case "ArrowUp":
      return at(current - columns);
    case "ArrowDown":
      return at(current + columns);
    case "Home":
      return 0;
    case "End":
      return count - 1;
    default:
      return null;
  }
}

/** The places a keyboard move key shifts the selection by, or null for other keys. */
export function moveStep(key: string, count: number, columns: number): number | null {
  switch (key) {
    case "ArrowLeft":
      return -1;
    case "ArrowRight":
      return 1;
    case "ArrowUp":
      return -columns;
    case "ArrowDown":
      return columns;
    case "Home":
      return -count;
    case "End":
      return count;
    default:
      return null;
  }
}

/** What a screen reader hears after a keyboard move: where the cuts are now (1-based). */
export function moveAnnouncement(next: readonly string[], ids: readonly string[], name: (id: string) => string): string {
  const moving = new Set(ids);
  const positions = next.flatMap((id, i) => (moving.has(id) ? [i + 1] : []));
  if (positions.length === 0) return "";
  const of = `of ${next.length}`;
  if (positions.length === 1) return `Moved ${name(ids[0]!)} to position ${positions[0]} ${of}.`;
  return `Moved ${positions.length} cuts to positions ${positions[0]}–${positions[positions.length - 1]} ${of}.`;
}
