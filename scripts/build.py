#!/usr/bin/env python3
"""Build Prompt Mono: a monospaced font that looks like an image model
hallucinated it.

Each glyph of JetBrains Mono is run through a seeded "hallucination" pipeline:

  1. chimera   - a clipped, sometimes mirrored, fragment of another letter is
                 fused into the glyph (the "is that an R or a K?" effect)
  2. ghosting  - a shifted copy of part of the glyph is merged or XOR-ed in,
                 like a diffusion model drawing a stroke twice
  3. erosion   - bites are taken out of strokes, leaving broken letters
  4. tendrils  - tapered, curling strokes grow out of the outline
  5. specks    - stray dots float near the letter
  6. warp      - the whole outline is bent by a smooth noise field, twisted
                 around a random point and melted downward in drips

Every glyph gets three different hallucinations (base, .v1, .v2). The `calt`
OpenType feature cycles between them, so repeated letters never look the same.

Everything is deterministic: the same --seed always produces the same font.
"""

import argparse
import hashlib
import math
import random
from pathlib import Path

import pathops
from fontTools.feaLib.builder import addOpenTypeFeaturesFromString
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.basePen import BasePen
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "sources" / "JetBrainsMono"
OUT = ROOT / "fonts" / "otf"

FAMILY = "Prompt Mono"
VERSION = "1.000"
VARIANTS = 3
ADVANCE = 600

# (style name, source file, weight class, is bold, is italic, approx stem width)
STYLES = [
    ("Regular", "JetBrainsMono-Regular.ttf", 400, False, False, 72),
    ("Bold", "JetBrainsMono-Bold.ttf", 700, True, False, 112),
    ("Italic", "JetBrainsMono-Italic.ttf", 400, False, True, 72),
    ("Bold Italic", "JetBrainsMono-BoldItalic.ttf", 700, True, True, 112),
]

CODEPOINTS = (
    list(range(0x20, 0x7F))
    + list(range(0xA0, 0x100))
    + [
        0x0131, 0x0152, 0x0153, 0x0160, 0x0161, 0x0178, 0x017D, 0x017E,
        0x0192, 0x02C6, 0x02DC, 0x2013, 0x2014, 0x2018, 0x2019, 0x201A,
        0x201C, 0x201D, 0x201E, 0x2020, 0x2021, 0x2022, 0x2026, 0x2030,
        0x2039, 0x203A, 0x20AC, 0x2122, 0x2190, 0x2191, 0x2192, 0x2193,
        0x2212, 0x2260, 0x2264, 0x2265, 0x25CF,
    ]
)

DONORS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789&@$%?#"


# --------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------

class CubicCollector(BasePen):
    """Collects every contour as a list of cubic segments (p0, c1, c2, p3).
    Lines and quadratics are promoted to cubics so they can bend when warped."""

    def __init__(self):
        super().__init__(None)
        self.contours = []
        self._cur = None
        self._start = None
        self._pt = None

    def _moveTo(self, pt):
        self._cur = []
        self._start = self._pt = pt

    def _lineTo(self, pt):
        p0 = self._pt
        c1 = (p0[0] + (pt[0] - p0[0]) / 3, p0[1] + (pt[1] - p0[1]) / 3)
        c2 = (p0[0] + 2 * (pt[0] - p0[0]) / 3, p0[1] + 2 * (pt[1] - p0[1]) / 3)
        self._cur.append((p0, c1, c2, pt))
        self._pt = pt

    def _curveToOne(self, c1, c2, pt):
        self._cur.append((self._pt, c1, c2, pt))
        self._pt = pt

    def _closePath(self):
        if self._pt != self._start:
            self._lineTo(self._start)
        if self._cur:
            self.contours.append(self._cur)
        self._cur = None

    _endPath = _closePath


def contours_of(path):
    pen = CubicCollector()
    path.draw(pen)
    return pen.contours


def path_from_contours(contours):
    p = pathops.Path()
    for c in contours:
        p.moveTo(*c[0][0])
        for _, c1, c2, p3 in c:
            p.cubicTo(*c1, *c2, *p3)
        p.close()
    return p


def polygon_path(points):
    p = pathops.Path()
    p.moveTo(*points[0])
    for pt in points[1:]:
        p.lineTo(*pt)
    p.close()
    return p


def ellipse(cx, cy, rx, ry, rot=0.0):
    pts = []
    for i in range(24):
        a = 2 * math.pi * i / 24
        x, y = rx * math.cos(a), ry * math.sin(a)
        pts.append((cx + x * math.cos(rot) - y * math.sin(rot),
                    cy + x * math.sin(rot) + y * math.cos(rot)))
    return polygon_path(pts)


def rect(x0, y0, x1, y1):
    return polygon_path([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])


def transformed(path, m):
    out = pathops.Path()
    path.draw(TransformPen(out.getPen(), m))
    return out


def op(a, b, kind):
    return pathops.op(a, b, kind, fix_winding=True)


def union(a, b):
    return op(a, b, pathops.PathOp.UNION)


def area(path):
    try:
        return abs(path.area)
    except Exception:
        return 0.0


def split_cubic(seg, t):
    p0, p1, p2, p3 = seg
    lerp = lambda a, b: (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
    a, b, c = lerp(p0, p1), lerp(p1, p2), lerp(p2, p3)
    d, e = lerp(a, b), lerp(b, c)
    f = lerp(d, e)
    return (p0, a, d, f), (f, e, c, p3)


def subdivide(seg, n):
    out = []
    rest = seg
    for i in range(n, 1, -1):
        first, rest = split_cubic(rest, 1.0 / i)
        out.append(first)
    out.append(rest)
    return out


def seg_len(seg):
    p0, p1, p2, p3 = seg
    d = lambda a, b: math.hypot(b[0] - a[0], b[1] - a[1])
    return (d(p0, p1) + d(p1, p2) + d(p2, p3) + d(p0, p3)) / 2


def outline_points(path):
    pts = []
    for c in contours_of(path):
        for seg in c:
            pts.append(seg[0])
    return pts


def poly_area(contour):
    pts = [s[0] for s in contour]
    return 0.5 * sum(pts[i][0] * pts[i - 1][1] - pts[i - 1][0] * pts[i][1]
                     for i in range(len(pts)))


# --------------------------------------------------------------------------
# Hallucination effects
# --------------------------------------------------------------------------

class Field:
    """Smooth displacement field: summed sinusoids + swirl + drips."""

    def __init__(self, rng, bounds, chaos):
        x0, y0, x1, y1 = bounds
        self.waves = []
        for _ in range(4):
            ang = rng.uniform(0, 2 * math.pi)
            freq = 2 * math.pi / rng.uniform(220, 750)
            self.waves.append((
                freq * math.cos(ang), freq * math.sin(ang),
                rng.uniform(0, 2 * math.pi), rng.uniform(0, 2 * math.pi),
                rng.uniform(8, 26) * chaos, rng.uniform(8, 26) * chaos,
            ))
        self.swirl = None
        if rng.random() < 0.55 * chaos + 0.1:
            self.swirl = (rng.uniform(x0, x1), rng.uniform(y0, y1),
                          rng.uniform(90, 260),
                          rng.choice([-1, 1]) * rng.uniform(0.25, 0.9) * chaos)
        self.drips = []
        if rng.random() < 0.45 * chaos:
            for _ in range(rng.randint(1, 2)):
                self.drips.append((rng.uniform(x0 + 20, x1 - 20),
                                   rng.uniform(18, 42),
                                   rng.uniform(60, 190) * chaos,
                                   y0 + rng.uniform(50, 140)))
        self.lean = rng.uniform(-0.06, 0.06) * chaos

    def __call__(self, x, y):
        dx = dy = 0.0
        for fx, fy, px, py, ax, ay in self.waves:
            dx += ax * math.sin(fx * x + fy * y + px)
            dy += ay * math.sin(fy * x - fx * y + py)
        dx += self.lean * (y - 270)
        if self.swirl:
            cx, cy, r, s = self.swirl
            vx, vy = x - cx, y - cy
            a = s * math.exp(-(vx * vx + vy * vy) / (r * r))
            ca, sa = math.cos(a), math.sin(a)
            dx += vx * ca - vy * sa - vx
            dy += vx * sa + vy * ca - vy
        for x0, w, strength, top in self.drips:
            fall = max(0.0, min(1.0, (top - y) / 140.0))
            dy -= strength * math.exp(-((x - x0) / w) ** 2) * fall ** 1.5
        return x + dx, y + dy


def warp(path, field):
    out = []
    for c in contours_of(path):
        segs = []
        for seg in c:
            segs.extend(subdivide(seg, max(1, math.ceil(seg_len(seg) / 32))))
        warped = [tuple(field(*p) for p in seg) for seg in segs]
        for i in range(len(warped)):  # keep contours watertight
            nxt = warped[(i + 1) % len(warped)]
            warped[i] = warped[i][:3] + (nxt[0],)
        out.append(warped)
    p = path_from_contours(out)
    p.simplify(fix_winding=True)
    return p


def tendril(rng, start, stem, chaos):
    """A confident, full-weight stroke that curls out of the letter, with a
    rounded end - the extra stroke a model adds because it "looked right"."""
    ang = rng.uniform(0, 2 * math.pi)
    length = rng.uniform(80, 210) * (0.7 + chaos * 0.4)
    curl = rng.uniform(-2.4, 2.4)
    steps = 16
    pts = []
    x, y = start
    for i in range(steps + 1):
        pts.append((x, y, ang))
        ang += curl / steps
        x += math.cos(ang) * length / steps
        y += math.sin(ang) * length / steps
    w0 = stem * rng.uniform(0.75, 1.0) / 2
    taper = rng.uniform(0.55, 0.9)
    left, right = [], []
    for i, (x, y, a) in enumerate(pts):
        w = w0 * (1 - (1 - taper) * i / steps)
        nx, ny = -math.sin(a), math.cos(a)
        left.append((x + nx * w, y + ny * w))
        right.append((x - nx * w, y - ny * w))
    x, y, a = pts[-1]
    w = w0 * taper
    cap = [(x + w * math.cos(a + math.pi / 2 - k * math.pi / 8),
            y + w * math.sin(a + math.pi / 2 - k * math.pi / 8)) for k in range(1, 8)]
    return polygon_path(left + cap + right[::-1])


def hallucinate(base, rng, donors, stem):
    if area(base) == 0:
        return base
    bx0, by0, bx1, by1 = base.bounds
    size = max(bx1 - bx0, by1 - by0)
    small = size < 260 or area(base) < 9000
    chaos = rng.uniform(0.45, 1.0) * (0.55 if small else 1.0)
    p = base
    pts = outline_points(base)

    # 1. chimera: fuse a fragment of another letter
    if not small and rng.random() < 0.6 * chaos + 0.15:
        donor = donors[rng.choice(list(donors))]
        if area(donor):
            dx0, dy0, dx1, dy1 = donor.bounds
            w, h = dx1 - dx0, dy1 - dy0
            if rng.random() < 0.5:   # horizontal band
                y0 = rng.uniform(dy0, dy1 - h * 0.35)
                clip = rect(dx0 - 50, y0, dx1 + 50, y0 + h * rng.uniform(0.3, 0.55))
            else:                     # vertical band
                x0 = rng.uniform(dx0, dx1 - w * 0.35)
                clip = rect(x0, dy0 - 50, x0 + w * rng.uniform(0.3, 0.55), dy1 + 50)
            frag = op(donor, clip, pathops.PathOp.INTERSECTION)
            sx = rng.uniform(0.8, 1.12) * (-1 if rng.random() < 0.25 else 1)
            sy = rng.uniform(0.8, 1.12)
            cx = (dx0 + dx1) / 2
            m = (sx, 0, rng.uniform(-0.15, 0.15), sy,
                 cx - sx * cx + rng.uniform(-70, 70), rng.uniform(-50, 50))
            p = union(p, transformed(frag, m))

    # 2. ghosting: a stroke drawn twice, or a XOR'd double exposure
    if rng.random() < 0.45 * chaos:
        y0 = rng.uniform(by0, by1)
        band = rect(bx0 - 60, y0 - 160, bx1 + 60, y0 + 160)
        ghost = op(base, band, pathops.PathOp.INTERSECTION)
        shift = transformed(ghost, (1, 0, 0, 1,
                                    rng.choice([-1, 1]) * rng.uniform(14, 40),
                                    rng.uniform(-25, 25)))
        kind = pathops.PathOp.XOR if rng.random() < 0.3 else pathops.PathOp.UNION
        p = op(p, shift, kind)

    # 3. erosion: bite chunks out of the strokes
    if not small and pts:
        for _ in range(rng.choice([0, 0, 1, 1, 2])):
            x, y = rng.choice(pts)
            r = stem * rng.uniform(0.45, 0.9)
            bite = ellipse(x, y, r, r * rng.uniform(0.5, 1.2), rng.uniform(0, 3))
            trial = op(p, bite, pathops.PathOp.DIFFERENCE)
            if area(trial) > area(p) * 0.75:
                p = trial

    # 4. tendrils: strokes that grow out of nowhere
    if pts:
        for _ in range(rng.choice([0, 0, 1, 1, 1, 2]) if not small else rng.choice([0, 0, 1])):
            p = union(p, tendril(rng, rng.choice(pts), stem, chaos))

    # 5. specks floating near the letter
    if rng.random() < 0.35 * chaos:
        for _ in range(rng.randint(1, 3)):
            r = rng.uniform(9, 26)
            p = union(p, ellipse(rng.uniform(bx0 - 40, bx1 + 40),
                                 rng.uniform(by0 - 40, by1 + 40),
                                 r, r * rng.uniform(0.6, 1.3), rng.uniform(0, 3)))

    # 6. warp everything with a smooth noise field
    p = warp(p, Field(rng, (bx0, by0, bx1, by1), chaos))

    # drop slivers left over by the boolean ops
    kept = [c for c in contours_of(p) if abs(poly_area(c)) > 400]
    p = path_from_contours(kept)
    p.simplify(fix_winding=True)
    return p


# --------------------------------------------------------------------------
# Font assembly
# --------------------------------------------------------------------------

def glyph_path(glyphset, name):
    rec = DecomposingRecordingPen(glyphset)
    glyphset[name].draw(rec)
    p = pathops.Path()
    rec.replay(p.getPen())
    p.simplify(fix_winding=True)
    return p


def rng_for(seed, *parts):
    h = hashlib.sha256(":".join(map(str, (seed,) + parts)).encode()).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


def build_style(style, src_file, weight, bold, italic, stem, seed):
    src = TTFont(SOURCES / src_file)
    cmap = src.getBestCmap()
    gs = src.getGlyphSet()

    codepoints = [cp for cp in CODEPOINTS if cp in cmap]
    base_names = []
    for cp in codepoints:
        if cmap[cp] not in base_names:
            base_names.append(cmap[cp])

    donors = {}
    for ch in DONORS:
        if ord(ch) in cmap:
            donors[ch] = glyph_path(gs, cmap[ord(ch)])

    order = [".notdef"] + base_names
    alt_names = {}
    paths = {}
    notdef = glyph_path(gs, ".notdef") if ".notdef" in gs else pathops.Path()
    paths[".notdef"] = notdef

    for name in base_names:
        base = glyph_path(gs, name)
        if area(base) == 0:
            paths[name] = base
            continue
        for v in range(VARIANTS):
            # the seed does not include the style, so Regular/Bold/Italic share
            # the same hallucinations
            rng = rng_for(seed, name, v)
            out = hallucinate(base, rng, donors, stem)
            if area(out) < area(base) * 0.3:
                out = base
            vname = name if v == 0 else f"{name}.v{v}"
            paths[vname] = out
            if v:
                alt_names.setdefault(name, []).append(vname)
    for name in base_names:
        order.extend(alt_names.get(name, []))

    charstrings, metrics = {}, {}
    for name in order:
        pen = T2CharStringPen(ADVANCE, None)
        paths[name].draw(pen)
        charstrings[name] = pen.getCharString()
        b = paths[name].bounds if area(paths[name]) else (0, 0, 0, 0)
        metrics[name] = (ADVANCE, int(round(b[0])))

    ps_style = style.replace(" ", "")
    ps_name = f"PromptMono-{ps_style}"
    fb = FontBuilder(1000, isTTF=False)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap({cp: cmap[cp] for cp in codepoints})
    fb.setupCFF(ps_name, {"FullName": f"{FAMILY} {style}", "FamilyName": FAMILY,
                          "Weight": "Bold" if bold else "Regular",
                          "isFixedPitch": True,
                          "ItalicAngle": src["post"].italicAngle},
                charstrings, {})
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=1020, descent=-300, lineGap=0)

    fb.setupNameTable({
        "copyright": "Copyright 2026 The Prompt Mono Project Authors. "
                     "Derived from JetBrains Mono, Copyright 2020 The JetBrains Mono "
                     "Project Authors (https://github.com/JetBrains/JetBrainsMono)",
        "familyName": FAMILY,
        "styleName": style,
        "uniqueFontIdentifier": f"{VERSION};PROMPT;{ps_name}",
        "fullName": f"{FAMILY} {style}",
        "psName": ps_name,
        "version": f"Version {VERSION}",
        "description": "A monospaced typeface that looks like an AI hallucinated it.",
        "licenseDescription": "This Font Software is licensed under the SIL Open Font "
                              "License, Version 1.1. This license is available with a "
                              "FAQ at: https://openfontlicense.org",
        "licenseInfoURL": "https://openfontlicense.org",
    })

    fs_selection = (0x20 if bold else 0) | (0x01 if italic else 0)
    if not fs_selection:
        fs_selection = 0x40
    fs_selection |= 0x80  # USE_TYPO_METRICS
    fb.setupOS2(
        version=4, usWeightClass=weight, usWidthClass=5, fsType=0,
        fsSelection=fs_selection, xAvgCharWidth=ADVANCE,
        sTypoAscender=1020, sTypoDescender=-300, sTypoLineGap=0,
        usWinAscent=1100, usWinDescent=450,
        sxHeight=550, sCapHeight=730, achVendID="PRMT",
        panose={"bFamilyType": 2, "bSerifStyle": 11,
                "bWeight": 8 if bold else 5, "bProportion": 9,
                "bContrast": 2, "bStrokeVariation": 2, "bArmStyle": 2,
                "bLetterForm": 3 if italic else 2, "bMidline": 2,
                "bXHeight": 4},
        ulCodePageRange1=0b11,
    )
    fb.setupPost(isFixedPitch=1, italicAngle=src["post"].italicAngle,
                 underlinePosition=-150, underlineThickness=50)
    fb.updateHead(macStyle=(1 if bold else 0) | (2 if italic else 0),
                  fontRevision=float(VERSION))

    # calt: cycle base -> .v1 -> .v2 so repeated letters always differ
    cycled = [n for n in base_names if n in alt_names]
    v0 = " ".join(cycled)
    v1 = " ".join(alt_names[n][0] for n in cycled)
    v2 = " ".join(alt_names[n][1] for n in cycled)
    fea = f"""
languagesystem DFLT dflt;
languagesystem latn dflt;
@V0 = [{v0}];
@V1 = [{v1}];
@V2 = [{v2}];
feature calt {{
    lookup cycle {{
        sub @V0 @V0' by @V1;
        sub @V1 @V0' by @V2;
    }} cycle;
}} calt;
"""
    addOpenTypeFeaturesFromString(fb.font, fea)

    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / f"{ps_name}.otf"
    fb.save(out)
    print(f"wrote {out.relative_to(ROOT)} ({len(order)} glyphs)")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", default="prompt-mono",
                    help="change this to get a completely different hallucination")
    ap.add_argument("--styles", nargs="*", default=[s[0] for s in STYLES],
                    help="subset of styles to build, e.g. --styles Regular")
    args = ap.parse_args()
    for s in STYLES:
        if s[0] in args.styles:
            build_style(*s, seed=args.seed)


if __name__ == "__main__":
    main()
