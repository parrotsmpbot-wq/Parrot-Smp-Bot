"""
Build-file reader: .litematic, .schem (Sponge/WorldEdit) and .nbt (structure).

A .litematic is gzipped NBT. Every region has a palette of block states and a bit-packed
long array (index = (y * sizeZ + z) * sizeX + x, entries packed across long boundaries).

parse_any(bytes, filename) -> Schematic
  .grid      numpy array (Y, Z, X) of palette ids (0 = air)
  .palette   list of (block_name, props_dict); index 0 is air
  .materials Counter(item_name -> amount)   (double slabs count 2, door tops don't count, ...)

Also holds the Discord helpers that find a build file in a message, including FORWARDED
messages (a forward keeps its files in message.message_snapshots[*].attachments).
"""
import re
import struct
import zlib
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

MAX_FILE_BYTES = 25 * 1024 * 1024        # compressed
MAX_NBT_BYTES = 256 * 1024 * 1024         # decompressed (zip-bomb guard)
MAX_VOLUME = 30_000_000                   # bounding box cells
AIR = {"minecraft:air", "minecraft:cave_air", "minecraft:void_air"}


class LitematicError(Exception):
    """A problem with the file the user can be told about."""


# ---------------------------------------------------------------------------
# Discord helpers (duck-typed, no discord import needed)
# ---------------------------------------------------------------------------

def message_attachments(message) -> list:
    """Attachments of the message itself plus those of any forwarded message(s)."""
    out = list(getattr(message, "attachments", None) or [])
    for snap in getattr(message, "message_snapshots", None) or []:
        out.extend(getattr(snap, "attachments", None) or [])
    return out


SCHEMATIC_EXTS = (".litematic", ".schem", ".nbt")


def is_schematic_name(filename) -> bool:
    return (filename or "").lower().endswith(SCHEMATIC_EXTS)


def litematic_attachments(message) -> list:
    """Build files in a message (sent or forwarded): .litematic, .schem and .nbt."""
    return [a for a in message_attachments(message) if is_schematic_name(a.filename)]


# ---------------------------------------------------------------------------
# NBT
# ---------------------------------------------------------------------------

class _Reader:
    def __init__(self, data: bytes):
        self.d = data
        self.p = 0

    def take(self, fmt):
        size = struct.calcsize(fmt)
        if self.p + size > len(self.d):
            raise LitematicError("The file is cut off (corrupt).")
        v = struct.unpack_from(fmt, self.d, self.p)[0]
        self.p += size
        return v

    def string(self):
        n = self.take(">H")
        if self.p + n > len(self.d):
            raise LitematicError("The file is cut off (corrupt).")
        s = self.d[self.p:self.p + n].decode("utf-8", "replace")
        self.p += n
        return s

    def array(self, dtype, count):
        nbytes = count * np.dtype(dtype).itemsize
        if count < 0 or self.p + nbytes > len(self.d):
            raise LitematicError("The file is cut off (corrupt).")
        a = np.frombuffer(self.d, dtype=dtype, count=count, offset=self.p)
        self.p += nbytes
        return a

    def payload(self, t, depth=0):
        if depth > 48:
            raise LitematicError("The file is nested too deeply (corrupt).")
        if t == 1:
            return self.take(">b")
        if t == 2:
            return self.take(">h")
        if t == 3:
            return self.take(">i")
        if t == 4:
            return self.take(">q")
        if t == 5:
            return self.take(">f")
        if t == 6:
            return self.take(">d")
        if t == 7:
            return self.array(">i1", self.take(">i"))
        if t == 8:
            return self.string()
        if t == 9:
            et = self.take(">b")
            n = self.take(">i")
            if n > 0 and et == 0:
                raise LitematicError("Bad list in the file.")
            return [self.payload(et, depth + 1) for _ in range(max(n, 0))]
        if t == 10:
            out = {}
            while True:
                ct = self.take(">b")
                if ct == 0:
                    return out
                name = self.string()
                out[name] = self.payload(ct, depth + 1)
        if t == 11:
            return self.array(">i4", self.take(">i"))
        if t == 12:
            return self.array(">u8", self.take(">i")).astype(np.uint64)
        raise LitematicError(f"Unknown NBT tag {t}.")


def _read_nbt(data: bytes) -> dict:
    r = _Reader(data)
    if r.take(">b") != 10:
        raise LitematicError("This isn't a build file (bad header).")
    r.string()
    return r.payload(10)


def _gunzip(data: bytes) -> bytes:
    try:
        d = zlib.decompressobj(wbits=31)
        out = d.decompress(data, MAX_NBT_BYTES)
        if d.unconsumed_tail:
            raise LitematicError("The file is too big once unpacked.")
        return out
    except zlib.error:
        raise LitematicError("This isn't a valid .litematic (not gzip data).")


# ---------------------------------------------------------------------------
# bit-packed block states
# ---------------------------------------------------------------------------

def _unpack(longs: np.ndarray, bits: int, count: int) -> np.ndarray:
    """Unpack `count` entries of `bits` bits each (packed across 64-bit boundaries)."""
    if len(longs) * 64 < count * bits:
        raise LitematicError("A region's block data is shorter than its size (corrupt).")
    out = np.empty(count, dtype=np.uint32)
    mask = np.uint64((1 << bits) - 1)
    chunk = 2_000_000
    last = len(longs) - 1
    for s in range(0, count, chunk):
        e = min(count, s + chunk)
        start = np.arange(s, e, dtype=np.uint64) * np.uint64(bits)
        li = (start >> np.uint64(6)).astype(np.intp)
        off = start & np.uint64(63)
        val = (longs[li] >> off) & mask
        spill = (off + np.uint64(bits)) > np.uint64(64)
        if spill.any():
            shift = np.where(spill, np.uint64(64) - off, np.uint64(0))
            nxt = longs[np.minimum(li + 1, last)]
            val = np.where(spill, val | ((nxt << shift) & mask), val)
        out[s:e] = val
    return out


# ---------------------------------------------------------------------------
# schematic
# ---------------------------------------------------------------------------

@dataclass
class Schematic:
    name: str
    author: str
    description: str
    size: tuple                      # (X, Y, Z)
    grid: np.ndarray                 # (Y, Z, X) palette ids
    palette: list                    # [(block_name, props_dict)]
    counts: np.ndarray               # blocks per palette id
    materials: Counter = field(default_factory=Counter)
    regions: int = 1
    data_version: int = 0
    file_size: int = 0

    @property
    def total_blocks(self) -> int:
        return int(self.counts[1:].sum())

    @property
    def volume(self) -> int:
        x, y, z = self.size
        return x * y * z


_FLUIDS = {"water", "lava", "bubble_column"}
_ALIAS_RE = [
    (re.compile(r"^(.*)_wall_(sign|hanging_sign|banner|head|skull)$"), r"\1_\2"),
    (re.compile(r"^(soul|redstone)_wall_torch$"), r"\1_torch"),
    (re.compile(r"^wall_torch$"), "torch"),
    (re.compile(r"^potted_.*$"), "flower_pot"),
    (re.compile(r"^redstone_wire$"), "redstone"),
    (re.compile(r"^tripwire$"), "string"),
    (re.compile(r"^(.*)_cauldron$"), "cauldron"),
]


def _item_for(name: str, props: dict):
    """(item_name, amount) one palette entry is worth, or None if it isn't an item you'd gather."""
    base = name.split(":", 1)[-1]
    if base in _FLUIDS or base in ("piston_head", "moving_piston", "fire", "soul_fire", "nether_portal",
                                  "end_portal", "end_gateway", "frosted_ice"):
        return None
    if props.get("half") == "upper" and (base.endswith("_door") or base in (
            "tall_grass", "large_fern", "sunflower", "lilac", "rose_bush", "peony", "tall_seagrass")):
        return None
    if props.get("part") == "head" and base.endswith("_bed"):
        return None
    amount = 2 if (base.endswith("_slab") and props.get("type") == "double") else 1
    for rx, repl in _ALIAS_RE:
        if rx.match(base):
            base = rx.sub(repl, base)
            break
    return base, amount


def _load_root(data: bytes) -> dict:
    """Bytes -> NBT root compound. Accepts gzip (normal) or raw NBT."""
    if len(data) > MAX_FILE_BYTES:
        raise LitematicError("That file is too big (max 25 MB).")
    try:
        raw = _gunzip(data) if data[:2] == b"\x1f\x8b" else data
        return _read_nbt(raw)
    except LitematicError:
        raise
    except Exception as e:                      # struct/numpy surprises -> friendly error
        raise LitematicError(f"Couldn't read the file ({type(e).__name__}).")


def parse_litematic(data: bytes) -> Schematic:
    return _litematic_from_root(_load_root(data), len(data))


def _litematic_from_root(root: dict, file_size: int) -> Schematic:
    regions = root.get("Regions")
    if not isinstance(regions, dict) or not regions:
        raise LitematicError("No regions found: is this really a .litematic?")
    meta = root.get("Metadata") or {}

    boxes = []
    for rname, reg in regions.items():
        try:
            pos = reg["Position"]
            size = reg["Size"]
            mn, ab = [], []
            for ax in "xyz":
                p, s = int(pos[ax]), int(size[ax])
                mn.append(p + s + 1 if s < 0 else p)
                ab.append(abs(s))
        except (KeyError, TypeError, ValueError):
            raise LitematicError("A region is missing its position/size (corrupt).")
        if min(ab) <= 0:
            continue
        boxes.append((rname, reg, mn, ab))
    if not boxes:
        raise LitematicError("The schematic is empty.")

    gmin = [min(b[2][i] for b in boxes) for i in range(3)]
    gmax = [max(b[2][i] + b[3][i] for b in boxes) for i in range(3)]
    X, Y, Z = (gmax[i] - gmin[i] for i in range(3))
    if X * Y * Z > MAX_VOLUME:
        raise LitematicError(f"That build is too big to render ({X}×{Y}×{Z}, max {MAX_VOLUME:,} blocks of space).")

    palette = [("minecraft:air", {})]
    pindex = {("minecraft:air", ()): 0}

    def gid(name, props):
        if name in AIR:
            return 0
        key = (name, tuple(sorted(props.items())))
        if key not in pindex:
            pindex[key] = len(palette)
            palette.append((name, props))
        return pindex[key]

    grid = np.zeros((Y, Z, X), dtype=np.uint16)
    for rname, reg, mn, ab in boxes:
        sx, sy, sz = ab
        lp = reg.get("BlockStatePalette") or []
        if not lp:
            continue
        gmap = np.array([gid(str(e.get("Name", "minecraft:air")),
                             {k: str(v) for k, v in (e.get("Properties") or {}).items()}) for e in lp],
                        dtype=np.uint32)
        bits = max(2, (len(lp) - 1).bit_length())
        longs = reg.get("BlockStates")
        if longs is None:
            continue
        idx = _unpack(np.asarray(longs, dtype=np.uint64), bits, sx * sy * sz)
        idx = np.minimum(idx, len(gmap) - 1)
        local = gmap[idx].reshape(sy, sz, sx)
        ox, oy, oz = (mn[i] - gmin[i] for i in range(3))
        view = grid[oy:oy + sy, oz:oz + sz, ox:ox + sx]
        mask = local != 0                       # later regions don't erase earlier ones with air
        view[mask] = local[mask].astype(np.uint16)
        if len(palette) > 65535:
            raise LitematicError("Too many different blocks in this build.")

    counts = np.zeros(len(palette), dtype=np.int64)
    for y in range(Y):
        counts += np.bincount(grid[y].ravel(), minlength=len(palette))
    counts[0] = 0

    materials = Counter()
    for i in range(1, len(palette)):
        if counts[i]:
            it = _item_for(*palette[i])
            if it:
                materials[it[0]] += int(counts[i]) * it[1]

    return Schematic(
        name=str(meta.get("Name") or ""), author=str(meta.get("Author") or ""),
        description=str(meta.get("Description") or ""), size=(X, Y, Z), grid=grid, palette=palette,
        counts=counts, materials=materials, regions=len(boxes),
        data_version=int(root.get("MinecraftDataVersion") or 0), file_size=file_size)


# ---------------------------------------------------------------------------
# .schem (Sponge / WorldEdit) and .nbt (vanilla structure) readers
# ---------------------------------------------------------------------------

def _parse_state(text: str):
    """'minecraft:oak_stairs[facing=north,half=bottom]' -> (name, {props})."""
    text = str(text)
    if "[" in text and text.endswith("]"):
        name, rest = text.split("[", 1)
        props = {}
        for part in rest[:-1].split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                props[k.strip()] = v.strip()
        return name, props
    return text, {}


def _varints(raw, count: int) -> np.ndarray:
    """Decode `count` Minecraft varints from a byte array (vectorised)."""
    b = np.asarray(raw).astype(np.uint8)
    if len(b) == count and not (b & 0x80).any():          # every value fits one byte (palette < 128)
        return b.astype(np.uint32)
    ends = np.flatnonzero((b & 0x80) == 0)
    if len(ends) < count:
        raise LitematicError("The block data is shorter than the build size (corrupt).")
    ends = ends[:count]
    starts = np.empty(count, dtype=np.intp)
    starts[0] = 0
    starts[1:] = ends[:-1] + 1
    used = int(ends[-1]) + 1
    b = b[:used]
    group = np.zeros(used, dtype=np.intp)
    group[starts[1:]] = 1
    group = np.cumsum(group)
    k = np.arange(used, dtype=np.intp) - starts[group]
    payload = (b & 0x7F).astype(np.uint64) << (np.uint64(7) * k.astype(np.uint64))
    return np.add.reduceat(payload, starts).astype(np.uint32)


def _finish(root_name, author, desc, X, Y, Z, grid_ids, plist, data_version, file_size) -> Schematic:
    """Shared tail: remap a palette onto a compact one, count blocks, work out materials."""
    if X * Y * Z > MAX_VOLUME:
        raise LitematicError(f"That build is too big to render ({X}×{Y}×{Z}, max {MAX_VOLUME:,} blocks of space).")
    palette = [("minecraft:air", {})]
    pindex = {("minecraft:air", ()): 0}
    gm = np.zeros(max(len(plist), 1), dtype=np.uint32)
    for i, (name, props) in enumerate(plist):
        if name in AIR:
            continue
        key = (name, tuple(sorted(props.items())))
        if key not in pindex:
            pindex[key] = len(palette)
            palette.append((name, props))
        gm[i] = pindex[key]
    if len(palette) > 65535:
        raise LitematicError("Too many different blocks in this build.")
    idx = np.minimum(grid_ids, len(gm) - 1)
    grid = gm[idx].astype(np.uint16).reshape(Y, Z, X)
    counts = np.zeros(len(palette), dtype=np.int64)
    for y in range(Y):
        counts += np.bincount(grid[y].ravel(), minlength=len(palette))
    counts[0] = 0
    materials = Counter()
    for i in range(1, len(palette)):
        if counts[i]:
            it = _item_for(*palette[i])
            if it:
                materials[it[0]] += int(counts[i]) * it[1]
    return Schematic(name=str(root_name or ""), author=str(author or ""), description=str(desc or ""),
                     size=(X, Y, Z), grid=grid, palette=palette, counts=counts, materials=materials,
                     regions=1, data_version=int(data_version or 0), file_size=file_size)


def _schem_from_root(root: dict, file_size: int) -> Schematic:
    """Sponge schematic v1/v2 (flat) and v3 (wrapped in 'Schematic', blocks under 'Blocks')."""
    sch = root.get("Schematic") if isinstance(root.get("Schematic"), dict) else root
    blocks = sch.get("Blocks") if isinstance(sch.get("Blocks"), dict) else sch
    try:
        X, Y, Z = int(sch["Width"]), int(sch["Height"]), int(sch["Length"])
        pal = blocks["Palette"]
        data = blocks.get("Data") if blocks.get("Data") is not None else blocks["BlockData"]
    except (KeyError, TypeError, ValueError):
        raise LitematicError("This .schem is missing its size, palette or block data (corrupt or unsupported).")
    if min(X, Y, Z) <= 0:
        raise LitematicError("The schematic is empty.")
    if X * Y * Z > MAX_VOLUME:
        raise LitematicError(f"That build is too big to render ({X}×{Y}×{Z}, max {MAX_VOLUME:,} blocks of space).")
    if not isinstance(pal, dict) or not pal:
        raise LitematicError("This .schem has an empty palette.")
    plist = [("minecraft:air", {})] * (max(int(v) for v in pal.values()) + 1)
    for text, i in pal.items():
        plist[int(i)] = _parse_state(text)
    ids = _varints(data, X * Y * Z)                      # order: (y * Length + z) * Width + x
    meta = sch.get("Metadata") or {}
    return _finish(meta.get("Name"), meta.get("Author"), meta.get("Description"),
                   X, Y, Z, ids, plist, sch.get("DataVersion"), file_size)


def _structure_from_root(root: dict, file_size: int) -> Schematic:
    """Vanilla structure block file (.nbt): size + palette + sparse block list."""
    try:
        X, Y, Z = (int(v) for v in root["size"])
        pal = root.get("palette")
        if pal is None and root.get("palettes"):
            pal = root["palettes"][0]
        blocks = root["blocks"]
    except (KeyError, TypeError, ValueError, IndexError):
        raise LitematicError("This .nbt isn't a structure file (missing size/palette/blocks).")
    if min(X, Y, Z) <= 0:
        raise LitematicError("The structure is empty.")
    if X * Y * Z > MAX_VOLUME:
        raise LitematicError(f"That build is too big to render ({X}×{Y}×{Z}, max {MAX_VOLUME:,} blocks of space).")
    plist = [(str(e.get("Name", "minecraft:air")), {k: str(v) for k, v in (e.get("Properties") or {}).items()})
             for e in (pal or [])]
    if not plist:
        raise LitematicError("This structure has an empty palette.")
    for i, (n, _p) in enumerate(plist):                  # exist in the file but aren't real blocks
        if n in ("minecraft:structure_void", "minecraft:jigsaw", "minecraft:structure_block"):
            plist[i] = ("minecraft:air", {})
    ids = np.zeros(X * Y * Z, dtype=np.uint32)           # unlisted cells are air (palette id 0 is replaced below)
    air_id = len(plist)
    plist.append(("minecraft:air", {}))
    ids[:] = air_id
    try:
        pos = np.array([b["pos"] for b in blocks], dtype=np.int64).reshape(-1, 3)
        st = np.array([b["state"] for b in blocks], dtype=np.int64)
    except (KeyError, TypeError, ValueError):
        raise LitematicError("A block in this structure is malformed (corrupt).")
    if len(pos):
        ok = ((pos >= 0) & (pos < np.array([X, Y, Z]))).all(axis=1) & (st >= 0) & (st < len(plist) - 1)
        pos, st = pos[ok], st[ok]
        ids[(pos[:, 1] * Z + pos[:, 2]) * X + pos[:, 0]] = st
    return _finish("", "", "", X, Y, Z, ids, plist, root.get("DataVersion"), file_size)


def parse_any(data: bytes, filename: str = "") -> Schematic:
    """Read a .litematic, .schem or .nbt. The format is detected from the file's CONTENT, so a
    renamed file still works; the file name is only used for error messages."""
    root = _load_root(data)
    size = len(data)
    if "Regions" in root:
        return _litematic_from_root(root, size)
    if "Schematic" in root or "Palette" in root or "BlockData" in root:
        return _schem_from_root(root, size)
    if "blocks" in root and ("palette" in root or "palettes" in root):
        return _structure_from_root(root, size)
    raise LitematicError("I couldn't recognise that file. Supported: .litematic, .schem and .nbt (structure).")
