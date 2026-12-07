"""
Renders a parsed Schematic to PNG bytes. CPU-bound: call from asyncio.to_thread.

Views (the viewer looks at the build from the +x/+z side for iso/front/side):
  iso    isometric 3D look with real block textures
  top    straight down, north up
  front  from the south (+z), x grows to the right
  side   from the east (+x)
"""
import io

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from utils import block_textures as bt
from utils.litematic import LitematicError, Schematic

BG = (30, 31, 34)
MAX_PIXELS = 3200           # longest side of any picture
MAX_VISIBLE = 700_000        # drawn blocks in the isometric view
VIEWS = ("iso", "top", "front", "side")
SHADE_LEFT, SHADE_RIGHT = 0.80, 0.60


def _shade(im: Image.Image, f: float) -> Image.Image:
    r, g, b, a = im.split()
    lut = [int(i * f) for i in range(256)]
    return Image.merge("RGBA", (r.point(lut), g.point(lut), b.point(lut), a))


class _Info:
    """Per-palette-id facts the views need."""

    def __init__(self, s: Schematic):
        n = len(s.palette)
        self.shape = ["skip"] * n
        self.opaque = np.zeros(n, dtype=bool)
        self.drawable = np.zeros(n, dtype=bool)
        for i in range(1, n):
            name, props = s.palette[i]
            sh, op = bt.classify(name, props)
            self.shape[i] = sh
            self.opaque[i] = op
            self.drawable[i] = sh != "skip" and s.counts[i] > 0


# ---------------------------------------------------------------------------
# isometric
# ---------------------------------------------------------------------------

def _affine(src: Image.Image, size, coeffs):
    return src.transform(size, Image.AFFINE, coeffs, resample=Image.NEAREST)


def _sprite(name: str, props: dict, shape: str, s: int):
    """(rgb, mask) cube sprite for one block at scale s (hw=2s, hh=s, vh=2s)."""
    hw, hh, vh = 2 * s, s, 2 * s
    W, H = 2 * hw, 2 * hh + vh
    if shape == "slab":
        f, base = 0.5, (0.5 if props.get("type") == "top" else 0.0)
    elif shape == "flat":
        f, base = 0.125, 0.0
    else:
        f, base = 1.0, 0.0
    dy = (1 - f - base) * vh                      # how far the top diamond sits below the cube top
    side_h = f * vh

    top = bt.face_texture(name, "top")
    side = bt.face_texture(name, "side")
    tw, th = top.size
    # top face
    a, b = tw / (2 * hw), tw / (2 * hh)
    d, e = -th / (2 * hw), th / (2 * hh)
    c = -tw / 2 - b * dy
    ff = th / 2 - e * dy
    top_im = _affine(top, (W, H), (a, b, c, d, e, ff))
    # side textures: crop the rows a partial block would show
    sw, sh_ = side.size
    if shape == "slab":
        side = side.crop((0, sh_ // 2, sw, sh_)) if base == 0 else side.crop((0, 0, sw, sh_ // 2))
    elif shape == "flat":
        side = side.crop((0, sh_ - max(1, sh_ // 8), sw, sh_))
    sw, sh_ = side.size
    sv = max(side_h, 1)
    # +z face (screen left)
    l_im = _affine(side, (W, H), (sw / hw, 0, 0,
                                  -sh_ * hh / (hw * sv), sh_ / sv, -sh_ * hh / sv - (sh_ / sv) * dy))
    # +x face (screen right)
    r_im = _affine(side, (W, H), (sw / hw, 0, -sw,
                                  sh_ * hh / (hw * sv), sh_ / sv, -3 * sh_ * hh / sv - (sh_ / sv) * dy))
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    out.alpha_composite(_shade(l_im, SHADE_LEFT))
    out.alpha_composite(_shade(r_im, SHADE_RIGHT))
    out.alpha_composite(top_im)
    mask = out.getchannel("A")
    return out.convert("RGB"), mask


def render_iso(s: Schematic) -> bytes:
    X, Y, Z = s.size
    info = _Info(s)
    g = s.grid
    # pick a scale so the picture fits
    sc = 8
    while sc > 1 and max((X + Z) * 2 * sc, (X + Z) * sc + Y * 2 * sc) > MAX_PIXELS:
        sc -= 1
    if max((X + Z) * 2 * sc, (X + Z) * sc + Y * 2 * sc) > MAX_PIXELS * 2:
        raise LitematicError("That build is too large for a readable isometric picture. Try the Top/Front/Side views.")

    draw = info.drawable[g]
    opq = info.opaque[g]
    pad = np.zeros((Y + 1, Z + 1, X + 1), dtype=bool)
    pad[:Y, :Z, :X] = opq
    hidden = pad[1:, :Z, :X] & pad[:Y, 1:, :X] & pad[:Y, :Z, 1:]       # +y, +z, +x neighbours all solid
    vis = draw & ~hidden
    ys, zs, xs = np.nonzero(vis)
    if len(ys) == 0:
        raise LitematicError("There's nothing visible to render in that file.")
    if len(ys) > MAX_VISIBLE:
        raise LitematicError(f"Too many visible blocks to draw ({len(ys):,}). Try the Top/Front/Side views.")
    order = np.lexsort((ys, zs, xs))                   # far -> near: x, then z, then y
    ys, zs, xs = ys[order], zs[order], xs[order]
    ids = g[ys, zs, xs]

    hw, hh, vh = 2 * sc, sc, 2 * sc
    W = (X + Z) * hw
    H = (X + Z) * hh + Y * vh
    canvas = Image.new("RGB", (W, H), BG)
    cache = {}
    px = (xs - zs + (Z - 1)) * hw
    py = (xs + zs) * hh + (Y - 1 - ys) * vh
    paste = canvas.paste
    for i in range(len(ids)):
        gid = int(ids[i])
        sp = cache.get(gid)
        if sp is None:
            name, props = s.palette[gid]
            sp = cache[gid] = _sprite(name, props, info.shape[gid], sc)
        paste(sp[0], (int(px[i]), int(py[i])), sp[1])
    return _png(canvas)


# ---------------------------------------------------------------------------
# orthographic views
# ---------------------------------------------------------------------------

def _first_hit(d: np.ndarray, grid: np.ndarray, axis: int, from_end: bool):
    """For every ray along `axis`, the palette id of the first drawable block (0 = none)."""
    dd = np.flip(d, axis) if from_end else d
    gg = np.flip(grid, axis) if from_end else grid
    idx = dd.argmax(axis=axis)
    has = dd.any(axis=axis)
    ids = np.take_along_axis(gg, np.expand_dims(idx, axis), axis=axis).squeeze(axis)
    return np.where(has, ids, 0)


def render_ortho(s: Schematic, view: str) -> bytes:
    info = _Info(s)
    g = s.grid
    d = info.drawable[g]
    if view == "top":
        ids = _first_hit(d, g, 0, True)                  # (Z, X): highest block, north at the top
        face, shade = "top", 1.0
    elif view == "front":
        ids = _first_hit(d, g, 1, True)[::-1]            # (Y, X): from +z, up is up
        face, shade = "side", 0.92
    else:
        ids = _first_hit(d, g, 2, True)[::-1, ::-1]      # (Y, Z): from +x, right = -z
        face, shade = "side", 0.80
    rows, cols = ids.shape
    if not ids.any():
        raise LitematicError("There's nothing visible to render in that file.")
    sc = max(1, min(16, MAX_PIXELS // max(rows, cols)))
    used = [int(i) for i in np.unique(ids) if i]
    if sc >= 4 and rows * cols <= 250_000:               # textured tiles
        tiles = {}
        for gid in used:
            t = bt.face_texture(s.palette[gid][0], face).resize((sc, sc), Image.NEAREST)
            if shade != 1.0:
                t = _shade(t, shade)
            tiles[gid] = (t.convert("RGB"), t.getchannel("A"))
        canvas = Image.new("RGB", (cols * sc, rows * sc), BG)
        ys, xs = np.nonzero(ids)
        for y, x in zip(ys.tolist(), xs.tolist()):
            t = tiles[int(ids[y, x])]
            canvas.paste(t[0], (x * sc, y * sc), t[1])
    else:                                                # flat colours (huge builds)
        lut = np.zeros((len(s.palette), 3), dtype=np.uint8)
        for gid in used:
            c = bt.average_color(s.palette[gid][0])
            lut[gid] = [int(v * shade) for v in c]
        arr = lut[ids]
        arr[ids == 0] = BG
        canvas = Image.fromarray(arr, "RGB")
        if sc > 1:
            canvas = canvas.resize((cols * sc, rows * sc), Image.NEAREST)
    return _png(canvas)


# ---------------------------------------------------------------------------
# colour palette picture
# ---------------------------------------------------------------------------

def _font(size):
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _pretty(name: str) -> str:
    return name.split(":", 1)[-1].replace("_", " ").title()


def palette_data(s: Schematic, top: int = 10):
    """[(rgb, share_percent, [block names])] for the main colours (similar shades are grouped)."""
    buckets = {}
    total = 0
    for i in range(1, len(s.palette)):
        n = int(s.counts[i])
        if n <= 0:
            continue
        name = s.palette[i][0]
        if bt.classify(name, s.palette[i][1])[0] == "skip":      # torches, flowers, signs...
            continue
        r, g, b = bt.average_color(name)
        key = (r // 40, g // 40, b // 40)
        bk = buckets.setdefault(key, {"n": 0, "rgb": np.zeros(3), "blocks": {}})
        bk["n"] += n
        bk["rgb"] += np.array([r, g, b]) * n
        bk["blocks"][name] = bk["blocks"].get(name, 0) + n
        total += n
    out = []
    for bk in sorted(buckets.values(), key=lambda b: -b["n"])[:top]:
        rgb = tuple(int(v) for v in bk["rgb"] / bk["n"])
        names = [_pretty(k) for k, _ in sorted(bk["blocks"].items(), key=lambda kv: -kv[1])[:3]]
        out.append((rgb, 100 * bk["n"] / max(total, 1), names))
    return out


def render_palette(s: Schematic) -> bytes:
    rows = palette_data(s)
    if not rows:
        raise LitematicError("No blocks to build a palette from.")
    rh, W = 64, 720
    im = Image.new("RGB", (W, rh * len(rows) + 16), BG)
    dr = ImageDraw.Draw(im)
    big, small = _font(20), _font(15)
    for i, (rgb, pct, names) in enumerate(rows):
        y = 8 + i * rh
        dr.rounded_rectangle([12, y, 12 + 90, y + rh - 10], radius=8, fill=rgb)
        dr.text((118, y + 4), "#%02X%02X%02X  ·  %.1f%%" % (*rgb, pct), font=big, fill=(240, 240, 240))
        dr.text((118, y + 32), ", ".join(names)[:70], font=small, fill=(170, 172, 178))
        bar = int((W - 130) * min(pct, 100) / 100)
        dr.rectangle([118, y + rh - 14, 118 + max(bar, 2), y + rh - 11], fill=rgb)
    return _png(im)


# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------

def _stack_size(item: str) -> int:
    if item.endswith(("_bed", "shulker_box")) or item in ("cake", "minecart"):
        return 1
    if item.endswith(("_sign", "_hanging_sign", "_banner")) or item in ("ender_pearl", "snowball", "egg", "bucket"):
        return 16
    return 64


def fmt_amount(item: str, n: int) -> str:
    st = _stack_size(item)
    if n <= st or st == 1:
        return f"{n:,}"
    full, rest = divmod(n, st)
    return f"{n:,} ({full:,} stack{'s' if full != 1 else ''}" + (f" + {rest}" if rest else "") + ")"


def materials_lines(s: Schematic):
    return [f"**{_pretty(item)}** — {fmt_amount(item, n)}"
            for item, n in sorted(s.materials.items(), key=lambda kv: (-kv[1], kv[0]))]


def _png(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=False, compress_level=6)
    return buf.getvalue()


def render_view(s: Schematic, view: str) -> bytes:
    if view == "iso":
        return render_iso(s)
    if view == "palette":
        return render_palette(s)
    return render_ortho(s, view)
