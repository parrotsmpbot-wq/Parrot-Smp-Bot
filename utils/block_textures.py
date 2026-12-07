"""
Block textures for the build renderer.

Lookup order for a block: static/textures/blocks/<texture>.png (drop your own pack / vanilla-jar
textures there and they win) -> downloaded on first use from PrismarineJS/minecraft-assets (jsDelivr)
into that same folder -> a flat colour (keyword table + hash) so nothing ever fails.
"""
import asyncio
import colorsys
import hashlib
from pathlib import Path

from PIL import Image, ImageDraw

from utils.log import get_logger
logger = get_logger(__name__)

TEX_DIR = Path(__file__).resolve().parent.parent / "static" / "textures" / "blocks"
CDN = "https://cdn.jsdelivr.net/gh/PrismarineJS/minecraft-assets@master/data/{v}/blocks/{n}.png"
VERSIONS = ("1.21.1", "1.20.2")

_MISSING: set = set()                    # candidates that don't exist anywhere (this process)
_LOCKS: dict = {}
_IMG: dict = {}                          # texture name -> RGBA image | None

# ---- texture name guessing --------------------------------------------------

_SHAPES = ("_stairs", "_slab", "_wall", "_fence_gate", "_fence", "_button", "_pressure_plate")
_SPECIAL = {
    "grass_block": (["grass_block_top"], ["grass_block_side"]),
    "mycelium": (["mycelium_top"], ["mycelium_side"]),
    "podzol": (["podzol_top"], ["podzol_side"]),
    "dirt_path": (["dirt_path_top"], ["dirt_path_side"]),
    "water": (["water_still"], ["water_still"]),
    "lava": (["lava_still"], ["lava_still"]),
    "crafting_table": (["crafting_table_top"], ["crafting_table_front", "crafting_table_side"]),
    "furnace": (["furnace_top"], ["furnace_front", "furnace_side"]),
    "blast_furnace": (["blast_furnace_top"], ["blast_furnace_front", "blast_furnace_side"]),
    "smoker": (["smoker_top"], ["smoker_front", "smoker_side"]),
    "bookshelf": (["oak_planks"], ["bookshelf"]),
    "snow": (["snow"], ["snow"]),
    "snow_block": (["snow"], ["snow"]),
    "quartz_block": (["quartz_block_top"], ["quartz_block_side"]),
    "smooth_quartz": (["quartz_block_bottom"], ["quartz_block_bottom"]),
    "sandstone": (["sandstone_top"], ["sandstone"]),
    "red_sandstone": (["red_sandstone_top"], ["red_sandstone"]),
    "tnt": (["tnt_top"], ["tnt_side"]),
    "hay_block": (["hay_block_top"], ["hay_block_side"]),
    "bricks": (["bricks"], ["bricks"]),
    "barrel": (["barrel_top"], ["barrel_side"]),
    "observer": (["observer_top"], ["observer_front"]),
    "dispenser": (["furnace_top"], ["dispenser_front"]),
    "dropper": (["furnace_top"], ["dropper_front"]),
    "piston": (["piston_top"], ["piston_side"]),
    "sticky_piston": (["piston_top_sticky"], ["piston_side"]),
}


def _uniq(seq):
    seen, out = set(), []
    for s in seq:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def candidates(block: str):
    """(top_candidates, side_candidates): texture names to try, best guess first."""
    base = block.split(":", 1)[-1]
    if base in _SPECIAL:
        return list(_SPECIAL[base][0]), list(_SPECIAL[base][1])
    b = base[6:] if base.startswith("waxed_") else base
    for suf in _SHAPES:
        if b.endswith(suf):
            b = b[: -len(suf)]
            break
    if "glass_pane" in b:
        b = b.replace("_pane", "")
    if b.endswith("_wood"):
        b = b[:-5] + "_log"
    if b.endswith("_bars") is False and b in ("iron",):
        b = "iron_block"
    stems = _uniq([b, b + "_planks", b + "_block", b + "s", b + "_bricks" if b.endswith("_brick") else b])
    if base.endswith("_door"):
        top = [base + "_top"]
        side = [base + "_bottom", base + "_top"]
    else:
        top = [base + "_top", b + "_top"]
        side = [base + "_side", b + "_side"]
    top = _uniq(top + stems + [s + "_top" for s in stems])
    side = _uniq(side + stems + [s + "_side" for s in stems])
    return top, side


# ---- block classification ---------------------------------------------------

_SKIP = ("torch", "poppy", "dandelion", "tulip", "orchid", "allium", "bluet", "oxeye", "cornflower",
         "lily_of_the_valley", "wither_rose", "sunflower", "lilac", "rose_bush", "peony", "sapling", "propagule",
         "short_grass", "tall_grass", "fern", "dead_bush", "vine", "sign", "banner", "button", "lever",
         "tripwire", "cobweb", "item_frame", "candle", "chain", "lantern", "end_rod", "lightning_rod", "bell",
         "pickle", "kelp", "seagrass", "flower", "mushroom", "roots", "coral_fan", "head", "skull", "fire",
         "ladder", "rail_ladder", "sweet_berry", "bamboo", "wheat", "carrots", "potatoes", "beetroots",
         "redstone_torch")
_FLAT = ("rail", "carpet", "pressure_plate", "redstone_wire", "repeater", "comparator", "lily_pad")
_CLEAR = ("glass", "leaves", "ice", "water", "pane", "bars", "fence", "wall", "trapdoor", "door", "scaffolding",
          "slime", "honey", "stairs")


def classify(name: str, props: dict):
    """-> (shape, opaque). shape: 'skip' | 'flat' | 'slab' | 'full'."""
    base = name.split(":", 1)[-1]
    if base == "grass":
        return "skip", False
    if base == "snow":
        return "flat", False
    if base.endswith("_slab"):
        return ("slab" if props.get("type") != "double" else "full"), props.get("type") == "double"
    if base.endswith("_wall_sign") or base.endswith("_wall_banner") or base.endswith("_wall_head"):
        return "skip", False
    if base.endswith(("_block", "_planks", "_mosaic")) or base == "sea_lantern" or "command" in base:
        return "full", base not in ("slime_block", "honey_block")
    if any(k in base for k in _FLAT):
        return "flat", False
    if any(k in base for k in _SKIP):
        return "skip", False
    if any(k in base for k in _CLEAR) and not base.endswith("_block"):
        return "full", False
    return "full", True


# ---- tints / fallback colours -----------------------------------------------

def tint_for(name: str, face: str):
    base = name.split(":", 1)[-1]
    if base == "water":
        return (63, 118, 228)
    if base == "grass_block":
        return (121, 192, 90) if face == "top" else None
    if base in ("grass", "short_grass", "tall_grass", "fern", "large_fern", "sugar_cane"):
        return (121, 192, 90)
    if base == "lily_pad":
        return (32, 128, 48)
    if base == "vine":
        return (72, 181, 24)
    if base.endswith("_leaves") and not base.startswith(("cherry", "azalea", "flowering")):
        if base.startswith(("spruce",)):
            return (97, 153, 97)
        if base.startswith(("birch",)):
            return (128, 167, 85)
        return (72, 181, 24)
    return None


_COLOR_WORDS = [("light_blue", (58, 175, 217)), ("light_gray", (142, 142, 134)), ("white", (233, 236, 236)),
                ("orange", (240, 118, 19)), ("magenta", (189, 68, 179)), ("yellow", (248, 197, 39)),
                ("lime", (112, 185, 25)), ("pink", (237, 141, 172)), ("gray", (62, 68, 71)),
                ("cyan", (21, 137, 145)), ("purple", (121, 42, 172)), ("blue", (53, 57, 157)),
                ("brown", (114, 71, 40)), ("green", (84, 109, 27)), ("red", (160, 39, 34)),
                ("black", (20, 21, 25))]
_DYED = ("wool", "concrete", "terracotta", "glass", "carpet", "banner", "bed", "shulker", "candle", "glazed")
_KEYWORDS = [("deepslate", (70, 70, 74)), ("netherrack", (110, 54, 54)), ("grass", (95, 159, 53)),
             ("leaves", (54, 120, 30)), ("water", (48, 86, 200)), ("lava", (220, 100, 20)),
             ("dirt", (134, 96, 67)), ("sand", (219, 207, 163)), ("snow", (248, 254, 254)),
             ("ice", (145, 183, 253)), ("cobble", (120, 120, 120)), ("stone", (125, 125, 125)),
             ("andesite", (136, 136, 137)), ("diorite", (190, 190, 190)), ("granite", (153, 106, 89)),
             ("brick", (150, 97, 83)), ("dark_oak", (66, 43, 20)), ("spruce", (104, 78, 48)),
             ("birch", (196, 179, 123)), ("jungle", (160, 115, 81)), ("acacia", (168, 90, 50)),
             ("mangrove", (117, 54, 48)), ("cherry", (226, 178, 172)), ("bamboo", (193, 173, 80)),
             ("crimson", (106, 43, 64)), ("warped", (43, 104, 99)), ("oak", (162, 130, 78)),
             ("iron", (216, 216, 216)), ("gold", (250, 238, 77)), ("diamond", (98, 219, 214)),
             ("emerald", (42, 203, 87)), ("copper", (192, 107, 79)), ("quartz", (235, 229, 222)),
             ("glass", (200, 225, 230)), ("obsidian", (15, 11, 25)), ("coal", (30, 30, 30)),
             ("redstone", (170, 15, 5)), ("terracotta", (152, 94, 67)), ("gravel", (131, 127, 126)),
             ("clay", (160, 166, 179)), ("prismarine", (99, 171, 158)), ("purpur", (169, 125, 169)),
             ("sandstone", (216, 203, 155)), ("basalt", (80, 80, 86)), ("blackstone", (42, 35, 40)),
             ("end_stone", (219, 222, 158)), ("bedrock", (85, 85, 85)), ("lapis", (31, 67, 140)),
             ("amethyst", (133, 97, 191)), ("glowstone", (171, 131, 84)), ("lantern", (250, 200, 100)),
             ("rail", (125, 110, 90)), ("tuff", (108, 109, 102)), ("calcite", (223, 224, 220)),
             ("moss", (89, 109, 45)), ("mud", (60, 57, 60)), ("concrete", (130, 130, 130)),
             ("wool", (233, 236, 236))]


def fallback_color(name: str):
    base = name.split(":", 1)[-1]
    if any(k in base for k in _DYED):
        for word, col in _COLOR_WORDS:
            if word in base:
                return col
    for word, col in _KEYWORDS:
        if word in base:
            return col
    h = hashlib.md5(base.encode()).digest()
    r, g, b = colorsys.hsv_to_rgb(h[0] / 255, 0.35 + h[1] / 600, 0.55 + h[2] / 700)
    return (int(r * 255), int(g * 255), int(b * 255))


def _flat_tile(color, size=16) -> Image.Image:
    im = Image.new("RGBA", (size, size), color + (255,))
    d = ImageDraw.Draw(im)
    edge = tuple(int(c * 0.82) for c in color) + (255,)
    d.rectangle([0, 0, size - 1, size - 1], outline=edge)
    return im


# ---- loading ----------------------------------------------------------------

def _load(name: str):
    if name in _IMG:
        return _IMG[name]
    img = None
    p = TEX_DIR / f"{name}.png"
    if p.is_file():
        try:
            im = Image.open(p).convert("RGBA")
            if im.height > im.width:                    # animated strip (water, lava, ...): first frame
                im = im.crop((0, 0, im.width, im.width))
            img = im
        except Exception as e:
            logger.warning(f"bad texture {p.name}: {e}")
    _IMG[name] = img
    return img


def _apply_tint(im: Image.Image, tint):
    if not tint:
        return im
    r, g, b, a = im.split()
    r = r.point(lambda v: v * tint[0] // 255)
    g = g.point(lambda v: v * tint[1] // 255)
    b = b.point(lambda v: v * tint[2] // 255)
    return Image.merge("RGBA", (r, g, b, a))


_FACES: dict = {}


def face_texture(name: str, face: str) -> Image.Image:
    """RGBA texture for 'top' or 'side' of a block (tinted). Falls back to a flat coloured tile."""
    key = (name, face)
    if key in _FACES:
        return _FACES[key]
    top, side = candidates(name)
    img = None
    for cand in (top if face == "top" else side):
        img = _load(cand)
        if img is not None:
            break
    if img is None:
        img = _flat_tile(fallback_color(name))
    else:
        img = _apply_tint(img, tint_for(name, face))
        if name.split(":", 1)[-1] == "water":
            r, g, b, a = img.split()
            img = Image.merge("RGBA", (r, g, b, a.point(lambda v: v * 170 // 255)))
    _FACES[key] = img
    return img


def average_color(name: str):
    """Mean visible colour over the block's top + side textures (or the fallback colour)."""
    px = [p for face in ("top", "side") for p in face_texture(name, face).getdata() if p[3] > 40]
    if not px:
        return fallback_color(name)
    n = len(px)
    return (sum(p[0] for p in px) // n, sum(p[1] for p in px) // n, sum(p[2] for p in px) // n)


# ---- downloading ------------------------------------------------------------

async def _have(session, cand: str) -> bool:
    if cand in _MISSING:
        return False
    if (TEX_DIR / f"{cand}.png").is_file():
        return True
    lock = _LOCKS.setdefault(cand, asyncio.Lock())
    async with lock:
        if cand in _MISSING:
            return False
        if (TEX_DIR / f"{cand}.png").is_file():
            return True
        for v in VERSIONS:
            try:
                async with session.get(CDN.format(v=v, n=cand)) as r:
                    if r.status == 200:
                        data = await r.read()
                        TEX_DIR.mkdir(parents=True, exist_ok=True)
                        (TEX_DIR / f"{cand}.png").write_bytes(data)
                        _IMG.pop(cand, None)
                        _FACES.clear()
                        return True
            except Exception as e:
                logger.debug(f"texture fetch {cand}: {e}")
                return False                      # network trouble: don't poison _MISSING
        _MISSING.add(cand)
        return False


async def ensure_textures(block_names, limit: int = 8):
    """Download the textures these blocks need (best candidate each). Never raises."""
    import aiohttp
    sem = asyncio.Semaphore(limit)
    names = sorted({n for n in block_names})
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async def one(name, face_list):
                async with sem:
                    for cand in face_list:
                        if await _have(session, cand):
                            return
            jobs = []
            for n in names:
                top, side = candidates(n)
                jobs.append(one(n, side))
                if top != side:
                    jobs.append(one(n, top))
            await asyncio.gather(*jobs)
    except Exception as e:
        logger.warning(f"texture download skipped: {e}")
