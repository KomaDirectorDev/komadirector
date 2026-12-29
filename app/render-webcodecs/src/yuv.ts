/**
 * RGBA (8-bit sRGB, opaque) to I420 with the BT.709 matrix in limited ("TV") range, in integer
 * fixed point so the result is the same on every machine. The output is tagged BT.709 limited
 * (`BT709_LIMITED`) and the encoder writes that into the stream, so players do not have to guess
 * the matrix or range (Chromium's own canvas conversion produced full-range output).
 *
 * Chroma is the 2x2 average of RGB, converted once. `width` and `height` must be even.
 */

export const BT709_LIMITED = {
  primaries: "bt709",
  transfer: "bt709",
  matrix: "bt709",
  fullRange: false,
} as const;

// BT.709 coefficients scaled to 8-bit limited range (Y 16..235, Cb/Cr 16..240), times 2^16.
const YR = 11966; // 0.182586
const YG = 40254; // 0.614231
const YB = 4064; // 0.062007
const UR = -6596; // -0.100644
const UG = -22189; // -0.338572
const UB = 28784; // 0.439216
const VR = 28784; // 0.439216
const VG = -26145; // -0.398942
const VB = -2639; // -0.040274
const ROUND = 1 << 15;

/** Bytes of an I420 frame of this size. */
export function i420Size(width: number, height: number): number {
  return width * height + 2 * (width / 2) * (height / 2);
}

export function rgbaToI420(rgba: Uint8ClampedArray | Uint8Array, width: number, height: number, out: Uint8Array): Uint8Array {
  if (width % 2 !== 0 || height % 2 !== 0) throw new Error(`I420 needs an even size, got ${width}x${height}`);
  if (rgba.length < width * height * 4) throw new Error("RGBA buffer too small");
  if (out.length < i420Size(width, height)) throw new Error("I420 buffer too small");
  // One 32-bit load per pixel. RGBA bytes read as a little-endian word: r | g << 8 | b << 16.
  const pixels = LITTLE_ENDIAN && rgba.byteOffset % 4 === 0 ? new Uint32Array(rgba.buffer, rgba.byteOffset, width * height) : null;
  const chromaWidth = width / 2;
  const uOffset = width * height;
  const vOffset = uOffset + chromaWidth * (height / 2);
  const yBase = (16 << 16) + ROUND;
  const cBase = (128 << 18) + 4 * ROUND;
  for (let y = 0; y < height; y += 2) {
    const row0 = y * width;
    const row1 = row0 + width;
    let c = (y / 2) * chromaWidth;
    for (let x = 0; x < width; x += 2, c++) {
      let r00, g00, b00, r01, g01, b01, r10, g10, b10, r11, g11, b11;
      if (pixels) {
        const p00 = pixels[row0 + x]!, p01 = pixels[row0 + x + 1]!, p10 = pixels[row1 + x]!, p11 = pixels[row1 + x + 1]!;
        r00 = p00 & 255; g00 = (p00 >>> 8) & 255; b00 = (p00 >>> 16) & 255;
        r01 = p01 & 255; g01 = (p01 >>> 8) & 255; b01 = (p01 >>> 16) & 255;
        r10 = p10 & 255; g10 = (p10 >>> 8) & 255; b10 = (p10 >>> 16) & 255;
        r11 = p11 & 255; g11 = (p11 >>> 8) & 255; b11 = (p11 >>> 16) & 255;
      } else {
        const p00 = (row0 + x) * 4, p01 = p00 + 4, p10 = (row1 + x) * 4, p11 = p10 + 4;
        r00 = rgba[p00]!; g00 = rgba[p00 + 1]!; b00 = rgba[p00 + 2]!;
        r01 = rgba[p01]!; g01 = rgba[p01 + 1]!; b01 = rgba[p01 + 2]!;
        r10 = rgba[p10]!; g10 = rgba[p10 + 1]!; b10 = rgba[p10 + 2]!;
        r11 = rgba[p11]!; g11 = rgba[p11 + 1]!; b11 = rgba[p11 + 2]!;
      }
      out[row0 + x] = (yBase + YR * r00 + YG * g00 + YB * b00) >> 16;
      out[row0 + x + 1] = (yBase + YR * r01 + YG * g01 + YB * b01) >> 16;
      out[row1 + x] = (yBase + YR * r10 + YG * g10 + YB * b10) >> 16;
      out[row1 + x + 1] = (yBase + YR * r11 + YG * g11 + YB * b11) >> 16;
      // Sums of four samples: shift two more bits to average.
      const r = r00 + r01 + r10 + r11;
      const g = g00 + g01 + g10 + g11;
      const b = b00 + b01 + b10 + b11;
      out[uOffset + c] = (cBase + UR * r + UG * g + UB * b) >> 18;
      out[vOffset + c] = (cBase + VR * r + VG * g + VB * b) >> 18;
    }
  }
  return out;
}

const LITTLE_ENDIAN = new Uint8Array(new Uint32Array([1]).buffer)[0] === 1;
