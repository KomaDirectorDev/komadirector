/**
 * Single-channel mask for the mask editor (FR-10): pure functions over a `Uint8Array`, one byte
 * per pixel (255 = regenerate, 0 = keep), so they run and are tested without a browser.
 *
 * Every editing function returns the rectangle it changed (or null), so the editor redraws and
 * remembers only that region: undo stores changed regions, not whole masks.
 */

export interface Mask {
  readonly width: number;
  readonly height: number;
  readonly data: Uint8Array;
}

export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** The pixels of `rect` before a change; restoring it undoes the change. */
export interface Patch {
  readonly rect: Rect;
  readonly pixels: Uint8Array;
}

export interface Point {
  x: number;
  y: number;
}

export const ON = 255;
export const OFF = 0;

export function createMask(width: number, height: number): Mask {
  if (!Number.isInteger(width) || !Number.isInteger(height) || width <= 0 || height <= 0) {
    throw new Error(`invalid mask size ${width}×${height}`);
  }
  return { width, height, data: new Uint8Array(width * height) };
}

export function fullRect(mask: Mask): Rect {
  return { x: 0, y: 0, w: mask.width, h: mask.height };
}

/** The smallest rectangle holding both; either may be null. */
export function unionRect(a: Rect | null, b: Rect | null): Rect | null {
  if (!a) return b;
  if (!b) return a;
  const x = Math.min(a.x, b.x);
  const y = Math.min(a.y, b.y);
  return { x, y, w: Math.max(a.x + a.w, b.x + b.w) - x, h: Math.max(a.y + a.h, b.y + b.h) - y };
}

function clip(mask: Mask, x0: number, y0: number, x1: number, y1: number): Rect | null {
  const x = Math.max(0, Math.floor(x0));
  const y = Math.max(0, Math.floor(y0));
  const r = Math.min(mask.width, Math.ceil(x1));
  const b = Math.min(mask.height, Math.ceil(y1));
  return r > x && b > y ? { x, y, w: r - x, h: b - y } : null;
}

/** Copy the pixels of `rect` (from `source`, default the mask's current data). */
export function capture(mask: Mask, rect: Rect, source: Uint8Array = mask.data): Patch {
  const pixels = new Uint8Array(rect.w * rect.h);
  for (let row = 0; row < rect.h; row++) {
    const start = (rect.y + row) * mask.width + rect.x;
    pixels.set(source.subarray(start, start + rect.w), row * rect.w);
  }
  return { rect: { ...rect }, pixels };
}

/** Put `patch` back and return the patch that redoes what it replaced. */
export function restore(mask: Mask, patch: Patch): Patch {
  const current = capture(mask, patch.rect);
  const { rect, pixels } = patch;
  for (let row = 0; row < rect.h; row++) {
    mask.data.set(pixels.subarray(row * rect.w, (row + 1) * rect.w), (rect.y + row) * mask.width + rect.x);
  }
  return current;
}

/** Paint a round brush of `radius` pixels along the segment `from` → `to`. */
export function stampLine(mask: Mask, from: Point, to: Point, radius: number, value: number): Rect | null {
  const r = Math.max(0.5, radius);
  const rect = clip(
    mask,
    Math.min(from.x, to.x) - r,
    Math.min(from.y, to.y) - r,
    Math.max(from.x, to.x) + r + 1,
    Math.max(from.y, to.y) + r + 1,
  );
  if (!rect) return null;
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const len2 = dx * dx + dy * dy;
  const r2 = r * r;
  for (let y = rect.y; y < rect.y + rect.h; y++) {
    const py = y + 0.5;
    for (let x = rect.x; x < rect.x + rect.w; x++) {
      const px = x + 0.5;
      // distance from the pixel centre to the segment
      const t = len2 === 0 ? 0 : Math.max(0, Math.min(1, ((px - from.x) * dx + (py - from.y) * dy) / len2));
      const ex = px - (from.x + t * dx);
      const ey = py - (from.y + t * dy);
      if (ex * ex + ey * ey <= r2) mask.data[y * mask.width + x] = value;
    }
  }
  return rect;
}

/** Fill the polygon (lasso) with `value`; even-odd rule at pixel centres. */
export function fillPolygon(mask: Mask, points: readonly Point[], value: number): Rect | null {
  if (points.length < 3) return null;
  const xs = points.map((p) => p.x);
  const ys = points.map((p) => p.y);
  const bounds = clip(mask, Math.min(...xs), Math.min(...ys), Math.max(...xs) + 1, Math.max(...ys) + 1);
  if (!bounds) return null;
  let changed: Rect | null = null;
  const crossings: number[] = [];
  for (let y = bounds.y; y < bounds.y + bounds.h; y++) {
    const py = y + 0.5;
    crossings.length = 0;
    for (let i = 0; i < points.length; i++) {
      const a = points[i]!;
      const b = points[(i + 1) % points.length]!;
      if (a.y <= py !== b.y <= py) crossings.push(a.x + ((py - a.y) / (b.y - a.y)) * (b.x - a.x));
    }
    crossings.sort((p, q) => p - q);
    for (let i = 0; i + 1 < crossings.length; i += 2) {
      // pixels whose centre lies inside [left, right)
      const start = Math.max(bounds.x, Math.ceil(crossings[i]! - 0.5));
      const end = Math.min(bounds.x + bounds.w, Math.ceil(crossings[i + 1]! - 0.5));
      if (end <= start) continue;
      mask.data.fill(value, y * mask.width + start, y * mask.width + end);
      changed = unionRect(changed, { x: start, y, w: end - start, h: 1 });
    }
  }
  return changed;
}

/** Flood-fill the 4-connected region of equal pixels around `seed` with `value`. */
export function floodFill(mask: Mask, seed: Point, value: number): Rect | null {
  const sx = Math.floor(seed.x);
  const sy = Math.floor(seed.y);
  if (sx < 0 || sy < 0 || sx >= mask.width || sy >= mask.height) return null;
  const { width, height, data } = mask;
  const target = data[sy * width + sx]!;
  if (target === value) return null;
  let minX = sx;
  let maxX = sx;
  let minY = sy;
  let maxY = sy;
  const stack: number[] = [sx, sy];
  while (stack.length > 0) {
    const y = stack.pop()!;
    const x0 = stack.pop()!;
    // scanline: extend left and right, then queue the rows above and below
    let left = x0;
    while (left > 0 && data[y * width + left - 1] === target) left--;
    let right = x0;
    if (data[y * width + right] !== target) continue;
    while (right + 1 < width && data[y * width + right + 1] === target) right++;
    data.fill(value, y * width + left, y * width + right + 1);
    minX = Math.min(minX, left);
    maxX = Math.max(maxX, right);
    minY = Math.min(minY, y);
    maxY = Math.max(maxY, y);
    for (const ny of [y - 1, y + 1]) {
      if (ny < 0 || ny >= height) continue;
      let x = left;
      while (x <= right) {
        if (data[ny * width + x] === target) {
          stack.push(x, ny);
          while (x <= right && data[ny * width + x] === target) x++;
        } else {
          x++;
        }
      }
    }
  }
  return { x: minX, y: minY, w: maxX - minX + 1, h: maxY - minY + 1 };
}

export function invert(mask: Mask): Rect {
  const { data } = mask;
  for (let i = 0; i < data.length; i++) data[i] = 255 - data[i]!;
  return fullRect(mask);
}

export function clear(mask: Mask): Rect | null {
  if (isEmpty(mask)) return null;
  mask.data.fill(OFF);
  return fullRect(mask);
}

export function isEmpty(mask: Mask): boolean {
  return !mask.data.some((v) => v !== OFF);
}

/** The share of the mask that will be regenerated, 0–1. */
export function coverage(mask: Mask): number {
  let sum = 0;
  for (const v of mask.data) sum += v;
  return sum / (255 * mask.data.length);
}

/**
 * Soften the mask edge over about `radius` pixels (three box blurs ≈ a Gaussian). Returns new
 * values; the painted mask itself stays hard so editing is unaffected.
 */
export function feather(mask: Mask, radius: number): Uint8Array {
  const r = Math.round(radius);
  if (r <= 0) return mask.data.slice();
  const { width, height } = mask;
  const src = Float32Array.from(mask.data);
  const tmp = new Float32Array(src.length);
  const box = Math.max(1, Math.round(r / 1.7)); // three passes of half-width `box` spread ≈ r
  for (let pass = 0; pass < 3; pass++) {
    blurLine(src, tmp, width, height, box, true);
    blurLine(tmp, src, width, height, box, false);
  }
  const out = new Uint8Array(src.length);
  for (let i = 0; i < src.length; i++) out[i] = Math.max(0, Math.min(255, Math.round(src[i]!)));
  return out;
}

/** One running-sum box blur along rows (`horizontal`) or columns, edges clamped. */
function blurLine(src: Float32Array, dst: Float32Array, width: number, height: number, r: number, horizontal: boolean): void {
  const lines = horizontal ? height : width;
  const len = horizontal ? width : height;
  const step = horizontal ? 1 : width;
  const scale = 1 / (2 * r + 1);
  for (let line = 0; line < lines; line++) {
    const base = horizontal ? line * width : line;
    const at = (i: number) => src[base + Math.max(0, Math.min(len - 1, i)) * step]!;
    let sum = 0;
    for (let i = -r; i <= r; i++) sum += at(i);
    for (let i = 0; i < len; i++) {
      dst[base + i * step] = sum * scale;
      sum += at(i + r + 1) - at(i - r);
    }
  }
}

/** Grey, opaque RGBA pixels of single-channel `values`, for encoding the mask as an image. */
export function toGreyRgba(values: Uint8Array): Uint8ClampedArray {
  const out = new Uint8ClampedArray(values.length * 4);
  for (let i = 0; i < values.length; i++) {
    const v = values[i]!;
    out[i * 4] = v;
    out[i * 4 + 1] = v;
    out[i * 4 + 2] = v;
    out[i * 4 + 3] = 255;
  }
  return out;
}

/** Tinted overlay pixels of `rect`: masked pixels in `rgba`, the rest transparent. */
export function overlayRgba(mask: Mask, rect: Rect, rgba: readonly [number, number, number, number]): Uint8ClampedArray {
  const out = new Uint8ClampedArray(rect.w * rect.h * 4);
  const [r, g, b, a] = rgba;
  for (let row = 0; row < rect.h; row++) {
    for (let col = 0; col < rect.w; col++) {
      const v = mask.data[(rect.y + row) * mask.width + rect.x + col]!;
      if (v === OFF) continue;
      const o = (row * rect.w + col) * 4;
      out[o] = r;
      out[o + 1] = g;
      out[o + 2] = b;
      out[o + 3] = Math.round((a * v) / 255);
    }
  }
  return out;
}

/** Undo history of changed regions, newest last; bounded so a long session stays small. */
export class MaskHistory {
  private undoStack: Patch[] = [];
  private redoStack: Patch[] = [];
  private readonly limit: number;
  constructor(limit = 50) {
    this.limit = limit;
  }

  /** Remember the pixels of `rect` from `before` (the mask's data before the change). */
  record(mask: Mask, rect: Rect | null, before: Uint8Array): void {
    if (!rect) return;
    this.undoStack.push(capture(mask, rect, before));
    if (this.undoStack.length > this.limit) this.undoStack.shift();
    this.redoStack = [];
  }

  undo(mask: Mask): Rect | null {
    const patch = this.undoStack.pop();
    if (!patch) return null;
    this.redoStack.push(restore(mask, patch));
    return patch.rect;
  }

  redo(mask: Mask): Rect | null {
    const patch = this.redoStack.pop();
    if (!patch) return null;
    this.undoStack.push(restore(mask, patch));
    return patch.rect;
  }

  get canUndo(): boolean {
    return this.undoStack.length > 0;
  }

  get canRedo(): boolean {
    return this.redoStack.length > 0;
  }

  /** Bytes held by the history (changed regions only). */
  get bytes(): number {
    return [...this.undoStack, ...this.redoStack].reduce((n, p) => n + p.pixels.length, 0);
  }
}
