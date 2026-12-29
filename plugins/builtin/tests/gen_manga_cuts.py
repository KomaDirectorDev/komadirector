"""Generate synthetic Japanese-manga-style example cuts and pages.

Everything is drawn procedurally (no AI, no third-party artwork), so the output
carries no licence restrictions and may be used for AI generation tests.

Output (default build/testdata/manga-synthetic/, gitignored):
  cuts/c001.png … c008.png   one file per panel, black and white, 300 dpi scale
  pages/page01.png, page02.png   the panels laid out right-to-left on A4 pages
  cuts.json                  panel boxes on each page, in reading order

Story (8 cuts): a girl on a school rooftop, a door bangs open, she turns and runs.
Consecutive cuts differ in shot size and pose, so each pair is a gap to fill.

Usage: uv run --with pillow plugins/builtin/tests/gen_manga_cuts.py [--out DIR]
"""
from __future__ import annotations

import argparse
import json
import math
import random
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

SS = 2  # supersampling factor
PAGE_SCALE = 1.5  # layout below is in 1654×2339 units; ×1.5 = A4 at 300 dpi
LW = 9  # main line width (supersampled px)
THIN = 4

FONT_CANDIDATES = [
    "C:/Windows/Fonts/YuGothB.ttc",
    "C:/Windows/Fonts/meiryob.ttc",
    "C:/Windows/Fonts/msgothic.ttc",
    "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
]


def font(size: int) -> ImageFont.FreeTypeFont | None:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return None


# ---------------------------------------------------------------- primitives

def smooth(pts, n=10, closed=True):
    """Catmull-Rom spline through pts."""
    out = []
    m = len(pts)
    rng = range(m) if closed else range(m - 1)
    for i in rng:
        p0 = pts[(i - 1) % m] if closed or i > 0 else pts[0]
        p1 = pts[i]
        p2 = pts[(i + 1) % m]
        p3 = pts[(i + 2) % m] if closed or i + 2 < m else pts[-1]
        for k in range(n):
            t = k / n
            t2, t3 = t * t, t * t * t
            out.append(tuple(
                0.5 * (2 * p1[j] + (-p0[j] + p2[j]) * t + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * t2
                       + (-p0[j] + 3 * p1[j] - 3 * p2[j] + p3[j]) * t3) for j in (0, 1)))
    if not closed:
        out.append(pts[-1])
    return out


def shape(d, pts, fill=255, outline=0, width=LW, n=10):
    sp = smooth(pts, n)
    d.polygon(sp, fill=fill)
    if outline is not None:
        d.line(sp + [sp[0]], fill=outline, width=width, joint="curve")


def tone(img, mask, spacing=14, radius=lambda x, y: 3.5):
    """Halftone dots (black) inside mask (L image, 255 = toned)."""
    w, h = img.size
    dots = Image.new("L", (w, h), 0)
    dd = ImageDraw.Draw(dots)
    row = 0
    y = 0.0
    while y < h + spacing:
        off = spacing / 2 if row % 2 else 0
        x = off
        while x < w + spacing:
            r = radius(x, y)
            if r > 0.3:
                dd.ellipse([x - r, y - r, x + r, y + r], fill=255)
            x += spacing
        y += spacing * 0.866
        row += 1
    img.paste(0, mask=ImageChops.multiply(dots, mask))


def mask_of(size, draw_fn):
    m = Image.new("L", size, 0)
    draw_fn(ImageDraw.Draw(m))
    return m


def focus_lines(d, w, h, cx, cy, inner, rng, count=220):
    R = math.hypot(w, h)
    for _ in range(count):
        a = rng.uniform(0, 2 * math.pi)
        da = rng.uniform(0.004, 0.012)
        r_in = inner * rng.uniform(1.0, 1.45)
        p_in = (cx + math.cos(a) * r_in, cy + math.sin(a) * r_in)
        d.polygon([p_in, (cx + math.cos(a - da) * R, cy + math.sin(a - da) * R),
                   (cx + math.cos(a + da) * R, cy + math.sin(a + da) * R)], fill=0)


def speed_lines(d, w, h, rng, count=140, y0=0, y1=None, keep_out=None):
    y1 = h if y1 is None else y1
    for _ in range(count):
        y = rng.uniform(y0, y1)
        length = rng.uniform(0.25, 0.8) * w
        x = rng.uniform(-0.2 * w, w)
        t = rng.uniform(1.5, 6)
        if keep_out and keep_out[0] < x + length / 2 < keep_out[2] and keep_out[1] < y < keep_out[3]:
            continue
        d.polygon([(x, y), (x + length * 0.5, y - t), (x + length, y), (x + length * 0.5, y + t)], fill=0)


def bubble(img, x, y, w, h, text, tail=None, size=70):
    d = ImageDraw.Draw(img)
    if tail:
        d.polygon([(x - w * 0.12, y), (x + w * 0.12, y), tail], fill=255, outline=0, width=LW)
        d.line([(x - w * 0.12, y), tail, (x + w * 0.12, y)], fill=0, width=LW, joint="curve")
    d.ellipse([x - w / 2, y - h / 2, x + w / 2, y + h / 2], fill=255, outline=0, width=LW)
    vertical_text(img, x, y, text, size)


def vertical_text(img, cx, cy, text, size):
    f = font(size)
    if f is None:
        return
    d = ImageDraw.Draw(img)
    cols = text.split("\n")
    col_w = size * 1.25
    x0 = cx + (len(cols) - 1) * col_w / 2  # first column on the right
    for ci, col in enumerate(cols):
        x = x0 - ci * col_w
        top = cy - len(col) * size * 1.08 / 2
        for i, ch in enumerate(col):
            y = top + i * size * 1.08
            if ch in "ー…―〜":
                tmp = Image.new("LA", (size * 2, size * 2), (255, 0))
                ImageDraw.Draw(tmp).text((size, size), ch, font=f, fill=(0, 255), anchor="mm")
                tmp = tmp.rotate(-90)
                img.paste(tmp.convert("L"), (int(x - size), int(y + size / 2 - size)), tmp.split()[1])
            elif ch in "、。":
                d.text((x + size * 0.3, y + size * 0.1), ch, font=f, fill=0, anchor="mm")
            else:
                d.text((x, y + size / 2), ch, font=f, fill=0, anchor="mm")


def sfx(img, x, y, text, size, angle=0):
    f = font(size)
    if f is None:
        return
    w = int(size * (len(text) + 1))
    tmp = Image.new("LA", (w, int(size * 2)), (255, 0))
    ImageDraw.Draw(tmp).text((w / 2, size), text, font=f, fill=(0, 255), anchor="mm",
                             stroke_width=max(6, size // 9), stroke_fill=(255, 255))
    tmp = tmp.rotate(angle, expand=True, resample=Image.BICUBIC)
    img.paste(tmp.convert("L"), (int(x - tmp.width / 2), int(y - tmp.height / 2)), tmp.split()[1])


def caption_box(img, x, y, text, size):
    lines = len(text.split("\n"))
    longest = max(len(c) for c in text.split("\n"))
    bw, bh = size * 1.25 * lines + size, size * 1.08 * longest + size
    d = ImageDraw.Draw(img)
    d.rectangle([x - bw / 2, y - bh / 2, x + bw / 2, y + bh / 2], fill=255, outline=0, width=THIN + 2)
    vertical_text(img, x, y, text, size)


# ---------------------------------------------------------------- character

def body(img, cx, top, R, h):
    """Sailor-uniform shoulders below a head of radius R; top = neck base y."""
    d = ImageDraw.Draw(img)
    shoulders = [(cx - 0.4 * R, top - 0.1 * R), (cx - 1.7 * R, top + 0.55 * R), (cx - 2.2 * R, h + LW),
                 (cx + 2.2 * R, h + LW), (cx + 1.7 * R, top + 0.55 * R), (cx + 0.4 * R, top - 0.1 * R)]
    d.polygon(shoulders, fill=255)
    d.line(shoulders, fill=0, width=LW, joint="curve")
    collar = [(cx - 0.42 * R, top - 0.05 * R), (cx - 1.65 * R, top + 0.6 * R), (cx - 1.35 * R, top + 1.05 * R),
              (cx, top + 1.3 * R), (cx + 1.35 * R, top + 1.05 * R), (cx + 1.65 * R, top + 0.6 * R),
              (cx + 0.42 * R, top - 0.05 * R), (cx, top + 0.9 * R)]
    m = mask_of(img.size, lambda md: md.polygon(collar, fill=255))
    tone(img, m, spacing=13, radius=lambda x, y: 3.6)
    d.line(collar + [collar[0]], fill=0, width=THIN, joint="curve")
    # collar stripe
    stripe = [(cx - 1.5 * R, top + 0.63 * R), (cx - 1.22 * R, top + 0.98 * R), (cx, top + 1.18 * R),
              (cx + 1.22 * R, top + 0.98 * R), (cx + 1.5 * R, top + 0.63 * R)]
    d.line(stripe, fill=255, width=THIN + 2, joint="curve")
    # scarf knot
    k = (cx, top + 1.25 * R)
    d.polygon([k, (cx - 0.45 * R, top + 1.6 * R), (cx - 0.2 * R, top + 2.1 * R)], fill=0)
    d.polygon([k, (cx + 0.45 * R, top + 1.6 * R), (cx + 0.2 * R, top + 2.1 * R)], fill=0)
    d.ellipse([k[0] - 0.13 * R, k[1] - 0.1 * R, k[0] + 0.13 * R, k[1] + 0.15 * R], fill=0)


def head(img, cx, cy, R, expr="calm", look=0.0, wind=0.0):
    """Front-facing head. expr: calm, surprised, determined. look: -1 left … 1 right."""
    d = ImageDraw.Draw(img)
    # back hair (long, black), blown by wind (positive = to the left)
    back = [(cx - 1.12 * R, cy - 0.3 * R), (cx - 1.3 * R - wind * R, cy + 1.2 * R),
            (cx - 1.05 * R - wind * 1.4 * R, cy + 2.1 * R), (cx - 0.55 * R, cy + 1.4 * R),
            (cx + 0.55 * R, cy + 1.4 * R), (cx + 1.05 * R - wind * 0.6 * R, cy + 2.1 * R),
            (cx + 1.3 * R - wind * 0.3 * R, cy + 1.2 * R), (cx + 1.12 * R, cy - 0.3 * R), (cx, cy - 1.25 * R)]
    shape(d, back, fill=0, outline=0)
    # neck
    d.rectangle([cx - 0.3 * R, cy + 0.6 * R, cx + 0.3 * R, cy + 1.45 * R], fill=255)
    d.line([(cx - 0.3 * R, cy + 0.6 * R), (cx - 0.3 * R, cy + 1.45 * R)], fill=0, width=LW)
    d.line([(cx + 0.3 * R, cy + 0.6 * R), (cx + 0.3 * R, cy + 1.45 * R)], fill=0, width=LW)
    # neck shadow (tone)
    m = mask_of(img.size, lambda md: md.polygon([(cx - 0.3 * R, cy + 0.75 * R), (cx + 0.3 * R, cy + 0.75 * R),
                                                 (cx + 0.3 * R, cy + 1.0 * R), (cx, cy + 1.15 * R),
                                                 (cx - 0.3 * R, cy + 1.0 * R)], fill=255))
    tone(img, m, spacing=11, radius=lambda x, y: 2.6)
    # face
    face = [(cx - 0.93 * R, cy - 0.7 * R), (cx - 0.95 * R, cy + 0.15 * R), (cx - 0.78 * R, cy + 0.6 * R),
            (cx - 0.35 * R, cy + 0.95 * R), (cx, cy + 1.05 * R), (cx + 0.35 * R, cy + 0.95 * R),
            (cx + 0.78 * R, cy + 0.6 * R), (cx + 0.95 * R, cy + 0.15 * R), (cx + 0.93 * R, cy - 0.7 * R),
            (cx, cy - 1.0 * R)]
    shape(d, face)
    # bangs
    top_arc = [(cx + math.cos(a) * 1.16 * R, cy - 0.15 * R + math.sin(a) * 1.12 * R)
               for a in [math.radians(t) for t in range(190, 351, 16)]]
    tips = [(cx + 1.02 * R, cy + 1.0 * R), (cx + 0.86 * R, cy - 0.15 * R), (cx + 0.66 * R, cy - 0.08 * R),
            (cx + 0.47 * R, cy - 0.42 * R), (cx + 0.26 * R, cy - 0.06 * R), (cx + 0.05 * R, cy - 0.45 * R),
            (cx - 0.16 * R, cy - 0.1 * R), (cx - 0.36 * R, cy - 0.44 * R), (cx - 0.56 * R, cy - 0.05 * R),
            (cx - 0.84 * R, cy - 0.2 * R), (cx - 1.02 * R, cy + 1.0 * R)]
    bangs = top_arc + tips
    d.polygon(bangs, fill=0)
    # hair highlight ring
    for a0 in range(205, 336, 9):
        a = math.radians(a0)
        x = cx + math.cos(a) * 0.78 * R
        y = cy - 0.3 * R + math.sin(a) * 0.62 * R
        d.polygon([(x - 0.05 * R, y), (x, y - 0.06 * R), (x + 0.05 * R, y), (x, y + 0.11 * R)], fill=255)

    # eyes
    for side in (-1, 1):
        ex, ey = cx + side * 0.42 * R, cy + 0.22 * R
        ew, eh = 0.36 * R, 0.44 * R
        if expr == "surprised":
            iw, ih = ew * 0.42, eh * 0.48
        else:
            iw, ih = ew * 0.78, eh * 0.9
        ix = ex + look * ew * 0.22
        iy = ey + eh * 0.04
        d.ellipse([ix - iw / 2, iy - ih / 2, ix + iw / 2, iy + ih / 2], fill=40, outline=0, width=THIN)
        pw, ph = iw * 0.5, ih * 0.55
        d.ellipse([ix - pw / 2, iy - ph / 2 + ih * 0.05, ix + pw / 2, iy + ph / 2 + ih * 0.05], fill=0)
        hr = iw * 0.22
        hx, hy = ix - iw * 0.18, iy - ih * 0.2
        d.ellipse([hx - hr, hy - hr, hx + hr, hy + hr], fill=255)
        d.ellipse([ix + iw * 0.15 - hr * 0.45, iy + ih * 0.22 - hr * 0.45,
                   ix + iw * 0.15 + hr * 0.45, iy + ih * 0.22 + hr * 0.45], fill=255)
        # upper lash (thick) with outer flick
        lash_y = ey - eh * (0.5 if expr != "surprised" else 0.55)
        inner_x, outer_x = ex - side * ew * 0.55, ex + side * ew * 0.62
        lash = [(inner_x, lash_y + eh * 0.12), (ex, lash_y - eh * 0.04), (outer_x, lash_y + eh * 0.08),
                (outer_x + side * ew * 0.12, lash_y + eh * 0.2), (outer_x, lash_y + eh * 0.2),
                (ex, lash_y + eh * 0.08), (inner_x, lash_y + eh * 0.2)]
        d.polygon(smooth(lash, 6), fill=0)
        # lower lid
        d.line([(ex - ew * 0.25, ey + eh * 0.52), (ex + ew * 0.3 * side, ey + eh * 0.5)], fill=0, width=THIN)
        # eyebrow
        by = ey - eh * (1.05 if expr == "surprised" else 0.85)
        if expr == "determined":
            d.line([(ex + side * ew * 0.5, by - eh * 0.1), (ex - side * ew * 0.45, by + eh * 0.12)],
                   fill=0, width=LW)
        else:
            d.arc([ex - ew * 0.5, by - eh * 0.1, ex + ew * 0.5, by + eh * 0.25], 200, 340, fill=0, width=THIN + 1)
        # blush hatching
        for k in range(3):
            bx = ex + side * ew * 0.1 + (k - 1) * ew * 0.18
            d.line([(bx + ew * 0.06, cy + 0.6 * R), (bx - ew * 0.06, cy + 0.72 * R)], fill=0, width=THIN - 1)
    # nose
    d.line([(cx + 0.04 * R, cy + 0.55 * R), (cx - 0.02 * R, cy + 0.6 * R)], fill=0, width=THIN)
    # mouth
    my = cy + 0.8 * R
    if expr == "surprised":
        d.ellipse([cx - 0.07 * R, my - 0.06 * R, cx + 0.07 * R, my + 0.1 * R], fill=60, outline=0, width=THIN)
    elif expr == "determined":
        d.line([(cx - 0.13 * R, my), (cx + 0.13 * R, my - 0.02 * R)], fill=0, width=THIN + 1)
    else:
        d.arc([cx - 0.12 * R, my - 0.1 * R, cx + 0.12 * R, my + 0.06 * R], 20, 160, fill=0, width=THIN)
    if expr == "surprised":  # sweat drop
        sx, sy = cx + 1.05 * R, cy - 0.35 * R
        drop = [(sx, sy - 0.25 * R), (sx + 0.1 * R, sy), (sx, sy + 0.08 * R), (sx - 0.1 * R, sy)]
        shape(d, drop, n=6)


def back_head(img, cx, cy, R, turn=0.0):
    """Head seen from behind, turning by `turn` (-1 … 1, toward the viewer's side)."""
    d = ImageDraw.Draw(img)
    s = 1 if turn >= 0 else -1
    if turn:  # cheek and eye corner peeking out on the turning side, behind the hair edge
        cheek = [(cx + s * 0.55 * R, cy - 0.35 * R), (cx + s * 1.12 * R, cy - 0.05 * R),
                 (cx + s * 1.14 * R, cy + 0.45 * R), (cx + s * 0.9 * R, cy + 0.9 * R),
                 (cx + s * 0.55 * R, cy + 0.95 * R)]
        shape(d, cheek)
        ex, ey = cx + s * 1.0 * R, cy + 0.12 * R
        d.polygon(smooth([(ex - s * 0.2 * R, ey - 0.12 * R), (ex + s * 0.1 * R, ey - 0.16 * R),
                          (ex + s * 0.16 * R, ey - 0.06 * R), (ex - s * 0.15 * R, ey - 0.06 * R)], 5), fill=0)
        d.ellipse([ex - 0.07 * R, ey - 0.08 * R, ex + 0.07 * R, ey + 0.12 * R], fill=0)
        d.line([(ex - s * 0.05 * R, cy + 0.62 * R), (ex + s * 0.1 * R, cy + 0.55 * R)], fill=0, width=THIN)
    # hair: round crown, straight sides, pointed ends
    crown = [(cx + math.cos(math.radians(t)) * 1.0 * R, cy - 0.1 * R + math.sin(math.radians(t)) * 1.05 * R)
             for t in range(180, 361, 12)]
    ends = []
    n = 9
    for i in range(n + 1):
        x = cx + R * 1.08 - i * 2.16 * R / n
        y = cy + (2.45 if i % 2 == 0 else 2.15) * R - abs(i - n / 2) * 0.06 * R
        ends.append((x, y))
    hair = crown + [(cx + 1.02 * R, cy + 0.6 * R), (cx + 1.1 * R, cy + 1.6 * R)] + ends +         [(cx - 1.1 * R, cy + 1.6 * R), (cx - 1.02 * R, cy + 0.6 * R)]
    d.polygon(hair, fill=0)
    for a0 in range(200, 341, 10):
        a = math.radians(a0)
        x, y = cx + math.cos(a) * 0.78 * R, cy - 0.15 * R + math.sin(a) * 0.72 * R
        d.polygon([(x - 0.05 * R, y), (x, y - 0.07 * R), (x + 0.05 * R, y), (x, y + 0.12 * R)], fill=255)
    for k in range(-3, 4):  # strands
        d.line([(cx + k * 0.24 * R, cy + 0.55 * R), (cx + k * 0.27 * R, cy + 2.0 * R)], fill=255, width=3)


def runner(d, x, y, s):
    """Small running silhouette, facing left, feet at y, height ~ s."""
    hip = (x, y - 0.48 * s)
    neck = (x - 0.1 * s, y - 0.82 * s)
    w = max(6, int(s * 0.07))
    d.ellipse([neck[0] - 0.12 * s, neck[1] - 0.24 * s, neck[0] + 0.1 * s, neck[1] - 0.02 * s], fill=0)
    d.polygon([(neck[0] + 0.05 * s, neck[1] - 0.2 * s), (neck[0] + 0.4 * s, neck[1] - 0.12 * s),
               (neck[0] + 0.06 * s, neck[1] - 0.05 * s)], fill=0)  # hair streaming
    d.line([neck, hip], fill=0, width=int(w * 1.4))
    d.polygon([(hip[0] - 0.14 * s, hip[1] + 0.12 * s), (hip[0] + 0.16 * s, hip[1] + 0.1 * s),
               (hip[0] + 0.03 * s, hip[1] - 0.12 * s)], fill=0)  # skirt
    d.line([neck, (x - 0.32 * s, y - 0.7 * s), (x - 0.4 * s, y - 0.86 * s)], fill=0, width=w, joint="curve")
    d.line([neck, (x + 0.12 * s, y - 0.6 * s), (x + 0.3 * s, y - 0.66 * s)], fill=0, width=w, joint="curve")
    d.line([hip, (x - 0.25 * s, y - 0.3 * s), (x - 0.22 * s, y)], fill=0, width=w, joint="curve")
    d.line([hip, (x + 0.2 * s, y - 0.25 * s), (x + 0.42 * s, y - 0.15 * s)], fill=0, width=w, joint="curve")


# ---------------------------------------------------------------- scenery

def sky(img, y_end, rng, clouds=3, dark_top=True):
    w, _ = img.size
    m = mask_of(img.size, lambda md: md.rectangle([0, 0, w, y_end], fill=255))
    tone(img, m, spacing=16, radius=lambda x, y: max(0.0, 5.2 * (1 - y / y_end)) if dark_top else 4.5)
    d = ImageDraw.Draw(img)
    for _ in range(clouds):
        cx, cy = rng.uniform(0.05, 0.95) * w, rng.uniform(0.15, 0.6) * y_end
        size = rng.uniform(0.06, 0.12) * min(w, 1.6 * y_end)
        blobs = [(cx + rng.uniform(-1.6, 1.6) * size, cy + rng.uniform(-0.4, 0.3) * size, size * rng.uniform(0.5, 0.9))
                 for _ in range(6)]
        for bx, by, r in blobs:
            d.ellipse([bx - r - LW, by - r - LW, bx + r + LW, by + r + LW], fill=0)
        for bx, by, r in blobs:
            d.ellipse([bx - r, by - r, bx + r, by + r], fill=255)


def skyline(img, base_y, rng, height, silhouette=False):
    w, _ = img.size
    d = ImageDraw.Draw(img)
    x = -20
    boxes = []
    while x < w:
        bw = rng.uniform(0.04, 0.1) * w
        bh = rng.uniform(0.3, 1.0) * height
        boxes.append((x, base_y - bh, x + bw, base_y))
        x += bw + rng.uniform(0, 0.01) * w
    if silhouette:
        for b in boxes:
            d.rectangle(b, fill=0)
        d.rectangle([0, base_y, w, img.size[1]], fill=0)
        return
    m = mask_of(img.size, lambda md: [md.rectangle(b, fill=255) for b in boxes])
    tone(img, m, spacing=12, radius=lambda x, y: 2.8)
    for b in boxes:
        d.rectangle(b, outline=0, width=THIN)
        wx = b[0] + 14
        while wx < b[2] - 20:
            wy = b[1] + 18
            while wy < b[3] - 24:
                if rng.random() < 0.5:
                    d.rectangle([wx, wy, wx + 10, wy + 14], fill=255)
                wy += 34
            wx += 26


def fence(img, y_top, y_bot, step):
    w, _ = img.size
    d = ImageDraw.Draw(img)
    for y in (y_top, y_top + (y_bot - y_top) * 0.15, y_bot):
        d.line([(0, y), (w, y)], fill=0, width=LW)
    x = step / 2
    while x < w:
        d.line([(x, y_top), (x, y_bot)], fill=0, width=THIN + 1)
        x += step


# ---------------------------------------------------------------- cuts

def c001(img, rng):  # wide establishing: rooftop, sky, small figure at fence
    w, h = img.size
    sky(img, int(h * 0.72), rng, clouds=4)
    skyline(img, int(h * 0.72), rng, h * 0.22)
    d = ImageDraw.Draw(img)
    floor = [(0, h * 0.8), (w, h * 0.8), (w, h), (0, h)]
    d.polygon(floor, fill=255)
    m = mask_of(img.size, lambda md: md.polygon(floor, fill=255))
    tone(img, m, spacing=12, radius=lambda x, y: 2.0)
    fence(img, h * 0.48, h * 0.8, w * 0.035)
    # small back-view figure at the fence
    fx, fy, s = w * 0.62, h * 0.55, h * 0.07
    d.rectangle([fx - 1.6 * s, fy + 1.4 * s, fx + 1.6 * s, h * 0.98], fill=255, outline=0, width=THIN + 1)
    back_head(img, fx, fy, s)
    bubble(img, w * 0.8, h * 0.24, 220, 300, "……", tail=(w * 0.68, h * 0.42), size=64)


def c002(img, rng):  # medium shot, looking right, wind
    w, h = img.size
    sky(img, h, rng, clouds=2)
    fence(img, h * 0.62, h * 0.95, w * 0.07)
    d = ImageDraw.Draw(img)
    for _ in range(9):  # wind strokes
        y = rng.uniform(0.08, 0.5) * h
        x = rng.uniform(0.0, 0.7) * w
        pts = [(x + k * w * 0.05, y + math.sin(k * 0.9) * h * 0.012) for k in range(8)]
        d.line(pts, fill=255, width=LW + 4, joint="curve")
        d.line(pts, fill=0, width=THIN, joint="curve")
    R = w * 0.19
    cx, cy = w * 0.5, h * 0.42
    body(img, cx, cy + 1.45 * R, R, h)
    head(img, cx, cy, R, expr="calm", look=0.8, wind=0.35)


def c003(img, rng):  # close-up, calm
    w, h = img.size
    m = mask_of(img.size, lambda md: md.rectangle([0, 0, w, h], fill=255))
    tone(img, m, spacing=14, radius=lambda x, y: 2.2 + 1.6 * (y / h))
    R = w * 0.34
    cx, cy = w * 0.56, h * 0.55
    body(img, cx, cy + 1.45 * R, R, h)
    head(img, cx, cy, R, expr="calm", look=0.5, wind=0.2)
    bubble(img, w * 0.17, h * 0.22, 230, 560, "風が、\n気持ちいい", tail=(w * 0.33, h * 0.4), size=60)


def c004(img, rng):  # wide: rooftop door bangs open
    w, h = img.size
    d = ImageDraw.Draw(img)
    speed_lines(d, w, h, rng, count=110, keep_out=(w * 0.55, 0, w, h))
    wall = [(w * 0.55, 0), (w, 0), (w, h), (w * 0.55, h)]
    d.polygon(wall, fill=255)
    m = mask_of(img.size, lambda md: md.polygon(wall, fill=255))
    tone(img, m, spacing=12, radius=lambda x, y: 3.0)
    door = [(w * 0.64, h * 0.1), (w * 0.86, h * 0.1), (w * 0.86, h * 1.0), (w * 0.64, h * 1.0)]
    d.polygon(door, fill=0)  # dark doorway
    leaf = [(w * 0.64, h * 0.1), (w * 0.5, h * 0.02), (w * 0.5, h * 1.0), (w * 0.64, h * 1.0)]
    d.polygon(leaf, fill=255, outline=0)
    d.line(leaf + [leaf[0]], fill=0, width=LW)
    d.ellipse([w * 0.525, h * 0.52, w * 0.545, h * 0.58], fill=0)  # knob
    for k in range(6):  # impact marks
        a = math.radians(150 + k * 12)
        d.line([(w * 0.5 + math.cos(a) * h * 0.25, h * 0.5 + math.sin(a) * h * 0.25),
                (w * 0.5 + math.cos(a) * h * 0.42, h * 0.5 + math.sin(a) * h * 0.42)], fill=0, width=LW)
    sfx(img, w * 0.24, h * 0.5, "バンッ!!", int(h * 0.26), angle=8)


def c005(img, rng):  # surprised close-up, focus lines
    w, h = img.size
    d = ImageDraw.Draw(img)
    R = w * 0.3
    cx, cy = w * 0.5, h * 0.5
    focus_lines(d, w, h, cx, cy + 0.2 * R, R * 1.7, rng)
    body(img, cx, cy + 1.45 * R, R, h)
    head(img, cx, cy, R, expr="surprised", look=-0.6)
    bubble(img, w * 0.84, h * 0.17, 200, 330, "えっ!?", tail=(w * 0.72, h * 0.3), size=72)


def c006(img, rng):  # tall: back view, turning toward the door
    w, h = img.size
    d = ImageDraw.Draw(img)
    sky(img, int(h * 0.5), rng, clouds=1, dark_top=False)
    R = w * 0.22
    cx, cy = w * 0.45, h * 0.4
    d.polygon([(cx - 0.4 * R, cy + 1.3 * R), (cx - 1.9 * R, cy + 2.0 * R), (cx - 2.2 * R, h + LW),
               (cx + 2.2 * R, h + LW), (cx + 1.9 * R, cy + 2.0 * R), (cx + 0.4 * R, cy + 1.3 * R)],
              fill=255, outline=0, width=LW)
    m = mask_of(img.size, lambda md: md.polygon([(cx - 1.9 * R, cy + 2.0 * R), (cx - 1.5 * R, cy + 3.1 * R),
                                                 (cx + 1.5 * R, cy + 3.1 * R), (cx + 1.9 * R, cy + 2.0 * R),
                                                 (cx, cy + 1.6 * R)], fill=255))
    tone(img, m, spacing=13, radius=lambda x, y: 3.6)  # sailor collar from behind
    back_head(img, cx, cy, R, turn=1)
    for k in range(4):  # motion arcs
        r = R * (1.5 + k * 0.18)
        d.arc([cx - r, cy - r, cx + r, cy + r], 290, 345, fill=0, width=THIN + 1)
    bubble(img, w * 0.24, h * 0.12, 190, 300, "誰…?", tail=(w * 0.33, h * 0.22), size=64)


def c007(img, rng):  # wide: determined face, speed lines, starts running
    w, h = img.size
    d = ImageDraw.Draw(img)
    speed_lines(d, w, h, rng, count=260)
    R = h * 0.3
    cx, cy = w * 0.66, h * 0.4
    d.ellipse([cx - 1.9 * R, cy - 1.6 * R, cx + 1.9 * R, cy + 2.4 * R], fill=255)  # white halo
    body(img, cx, cy + 1.45 * R, R, h)
    head(img, cx, cy, R, expr="determined", look=-0.9, wind=-0.5)
    sfx(img, w * 0.2, h * 0.5, "ダッ", int(h * 0.42), angle=-6)


def c008(img, rng):  # wide: sunset, skyline silhouette, tiny runner, narration
    w, h = img.size
    m = mask_of(img.size, lambda md: md.rectangle([0, 0, w, h], fill=255))
    tone(img, m, spacing=15, radius=lambda x, y: 1.0 + 5.0 * (y / h) ** 1.4)
    d = ImageDraw.Draw(img)
    sun_r = h * 0.22
    d.ellipse([w * 0.3 - sun_r, h * 0.62 - sun_r, w * 0.3 + sun_r, h * 0.62 + sun_r], fill=255)
    skyline(img, int(h * 0.78), rng, h * 0.35, silhouette=True)
    d.rectangle([0, h * 0.86, w, h], fill=255)
    d.line([(0, h * 0.86), (w, h * 0.86)], fill=0, width=LW)
    runner(d, w * 0.72, h * 0.97, h * 0.14)
    caption_box(img, w * 0.9, h * 0.32, "その日、\n風が変わった。", 52)


CUTS = [c001, c002, c003, c004, c005, c006, c007, c008]

# Panel boxes in 1654×2339 page units; listed in reading order (right to left, top to bottom).
PAGES = [
    [("c001", (90, 110, 1564, 700)), ("c002", (840, 750, 1564, 1500)),
     ("c003", (90, 750, 810, 1500)), ("c004", (90, 1550, 1564, 2229))],
    [("c005", (700, 110, 1564, 1000)), ("c006", (90, 110, 670, 1000)),
     ("c007", (90, 1050, 1564, 1640)), ("c008", (90, 1690, 1564, 2229))],
]


def render_cut(fn, size, seed):
    w, h = size
    img = Image.new("L", (w * SS, h * SS), 255)
    fn(img, random.Random(seed))
    ImageDraw.Draw(img).rectangle([0, 0, w * SS - 1, h * SS - 1], outline=0, width=LW + 3)
    return img.resize((w, h), Image.LANCZOS)


def default_out_dir() -> Path:
    """Default gitignored output directory under the repository root's build/ folder."""
    return Path(__file__).resolve().parents[3] / "build" / "testdata" / "manga-synthetic"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for synthetic manga cut generation."""
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--out", type=Path, default=default_out_dir())
    ap.add_argument("--seed", type=int, default=7)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if font(10) is None:
        print("warning: no CJK font found; speech bubbles and sound effects will be empty")
    (args.out / "cuts").mkdir(parents=True, exist_ok=True)
    (args.out / "pages").mkdir(parents=True, exist_ok=True)
    fns = {f.__name__: f for f in CUTS}
    pw, ph = round(1654 * PAGE_SCALE), round(2339 * PAGE_SCALE)
    manifest = {"generator": "plugins/builtin/tests/gen_manga_cuts.py", "seed": args.seed,
                "reading_order": "right-to-left", "page_size": [pw, ph], "pages": []}
    for pi, panels in enumerate(PAGES, start=1):
        page = Image.new("L", (pw, ph), 255)
        entries = []
        for name, box in panels:
            x0, y0, x1, y1 = (round(v * PAGE_SCALE) for v in box)
            cut = render_cut(fns[name], (x1 - x0, y1 - y0), args.seed * 100 + int(name[1:]))
            cut.save(args.out / "cuts" / f"{name}.png", optimize=True)
            page.paste(cut, (x0, y0))
            entries.append({"cut": name, "box": [x0, y0, x1, y1]})
            print(f"{name}  {x1 - x0}×{y1 - y0}", flush=True)
        page.save(args.out / "pages" / f"page{pi:02d}.png", optimize=True)
        manifest["pages"].append({"file": f"pages/page{pi:02d}.png", "panels": entries})
    (args.out / "cuts.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print("wrote", args.out)


if __name__ == "__main__":
    main()
