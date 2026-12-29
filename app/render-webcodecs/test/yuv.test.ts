import assert from "node:assert/strict";
import test from "node:test";
import { i420Size, rgbaToI420 } from "../src/yuv.ts";

function solid(width: number, height: number, [r, g, b]: [number, number, number], offset = 0): Uint8Array {
  const bytes = new Uint8Array(offset + width * height * 4).subarray(offset);
  for (let i = 0; i < width * height; i++) bytes.set([r, g, b, 255], i * 4);
  return bytes;
}

const planes = (out: Uint8Array, width: number, height: number) => {
  const y = width * height;
  const c = (width / 2) * (height / 2);
  return { y: out[0], u: out[y], v: out[y + c] };
};

test("BT.709 limited range: black, white, grey and the primaries", () => {
  const cases: [[number, number, number], { y: number; u: number; v: number }][] = [
    [[0, 0, 0], { y: 16, u: 128, v: 128 }],
    [[255, 255, 255], { y: 235, u: 128, v: 128 }],
    [[128, 128, 128], { y: 126, u: 128, v: 128 }],
    // ITU-R BT.709 colour bars at 100%: R (63, 102, 240), G (173, 42, 26), B (32, 240, 118).
    [[255, 0, 0], { y: 63, u: 102, v: 240 }],
    [[0, 255, 0], { y: 173, u: 42, v: 26 }],
    [[0, 0, 255], { y: 32, u: 240, v: 118 }],
  ];
  for (const [rgb, expected] of cases) {
    const out = rgbaToI420(solid(4, 2, rgb), 4, 2, new Uint8Array(i420Size(4, 2)));
    assert.deepEqual(planes(out, 4, 2), expected, `rgb ${rgb.join(",")}`);
  }
});

test("the word and the byte paths give the same result; chroma is the 2x2 average", () => {
  const width = 6;
  const height = 4;
  const aligned = new Uint8Array(width * height * 4);
  for (let i = 0; i < aligned.length; i++) aligned[i] = (i * 37 + 11) % 256;
  for (let i = 3; i < aligned.length; i += 4) aligned[i] = 255;
  const unaligned = new Uint8Array(aligned.length + 1).subarray(1);
  unaligned.set(aligned);
  const a = rgbaToI420(aligned, width, height, new Uint8Array(i420Size(width, height)));
  const b = rgbaToI420(unaligned, width, height, new Uint8Array(i420Size(width, height)));
  assert.deepEqual(a, b);
  // A block of black and white averages to mid-grey chroma (neutral).
  const checker = new Uint8Array(2 * 2 * 4);
  checker.set([0, 0, 0, 255, 255, 255, 255, 255, 255, 255, 255, 255, 0, 0, 0, 255]);
  const out = rgbaToI420(checker, 2, 2, new Uint8Array(i420Size(2, 2)));
  assert.deepEqual([...out], [16, 235, 235, 16, 128, 128]);
});

test("odd sizes and short buffers are refused", () => {
  assert.throws(() => rgbaToI420(new Uint8Array(3 * 2 * 4), 3, 2, new Uint8Array(100)), /even/);
  assert.throws(() => rgbaToI420(new Uint8Array(4), 2, 2, new Uint8Array(6)), /RGBA buffer/);
  assert.throws(() => rgbaToI420(new Uint8Array(16), 2, 2, new Uint8Array(5)), /I420 buffer/);
});
