// A minimal animated GIF writer for the tests: one global palette, one full frame per picture,
// LZW codes kept at 9 bits by a clear code every 254 pixels (valid GIF, not small).
import { writeFileSync } from "node:fs";

export type Rgb = readonly [number, number, number];

/** Writes `frames` (one colour per pixel, row by row) as a looping GIF at `delayMs` per frame. */
export function writeGif(file: string, width: number, height: number, frames: readonly (readonly Rgb[])[], delayMs = 100): string {
  const palette: Rgb[] = [];
  const indexOf = new Map<string, number>();
  const indexed = frames.map((pixels) => {
    if (pixels.length !== width * height) throw new Error("a frame has the wrong number of pixels");
    return pixels.map((rgb) => {
      const key = rgb.join(",");
      let index = indexOf.get(key);
      if (index === undefined) {
        index = palette.length;
        if (index > 255) throw new Error("more than 256 colours");
        palette.push(rgb);
        indexOf.set(key, index);
      }
      return index;
    });
  });
  const bytes: number[] = [];
  const word = (value: number) => bytes.push(value & 0xff, (value >> 8) & 0xff);
  bytes.push(...Buffer.from("GIF89a", "ascii"));
  word(width);
  word(height);
  bytes.push(0xf7, 0, 0); // global colour table of 256 entries
  for (let i = 0; i < 256; i++) bytes.push(...(palette[i] ?? [0, 0, 0]));
  // Loop forever (NETSCAPE2.0).
  bytes.push(0x21, 0xff, 11, ...Buffer.from("NETSCAPE2.0", "ascii"), 3, 1, 0, 0, 0);
  for (const pixels of indexed) {
    bytes.push(0x21, 0xf9, 4, 0x04); // graphic control: disposal 1 (keep)
    word(Math.round(delayMs / 10));
    bytes.push(0, 0);
    bytes.push(0x2c);
    word(0);
    word(0);
    word(width);
    word(height);
    bytes.push(0);
    bytes.push(8); // LZW minimum code size
    const data = lzw(pixels);
    for (let at = 0; at < data.length; at += 255) {
      const block = data.slice(at, at + 255);
      bytes.push(block.length, ...block);
    }
    bytes.push(0);
  }
  bytes.push(0x3b);
  writeFileSync(file, Uint8Array.from(bytes));
  return file;
}

/** Every pixel as a literal 9-bit code, with a clear code before the table would need 10 bits. */
function lzw(pixels: readonly number[]): number[] {
  const CLEAR = 256;
  const END = 257;
  const out: number[] = [];
  let buffer = 0;
  let bits = 0;
  const code = (value: number) => {
    buffer |= value << bits;
    bits += 9;
    while (bits >= 8) {
      out.push(buffer & 0xff);
      buffer >>= 8;
      bits -= 8;
    }
  };
  for (let i = 0; i < pixels.length; i++) {
    if (i % 254 === 0) code(CLEAR);
    code(pixels[i]!);
  }
  code(END);
  if (bits > 0) out.push(buffer & 0xff);
  return out;
}
