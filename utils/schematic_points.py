"""
Schematic points + leaderboard logic (no Discord objects, so it is easy to test).

Settings live in their own `schematic_settings` doc ({_id: guild_id, role_id, points_default}):
  points_default          int   points per schematic when a forwarded build has no override (default 10)
  role_id                 str   role that may edit / delete schematics and see the board ("" = server owner only)
  forward_channel_ids     list  staff channels whose .litematic messages are forwarded automatically
  post_channel_id         str   where a forwarded file is posted as a numbered record

Each `schematics` record carries, from the moment it is posted:
  points       int   points this schematic is worth (0 = none)
  awarded_to   str   Discord ID of the staff member who forwarded it ("" = nobody, e.g. "Add by hand")
Deleting a record removes its points automatically. Editing never changes points.
"""
import re
from typing import Iterable, Optional

DEFAULT_POINTS = 10
MAX_POINTS = 100_000
LEADERBOARD_SIZE = 10


def clamp_points(value, default: Optional[int] = None) -> Optional[int]:
    """Whole number 0..MAX_POINTS, or `default` for blank / invalid input."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return n if 0 <= n <= MAX_POINTS else default


def default_points(settings: Optional[dict]) -> int:
    n = clamp_points((settings or {}).get("points_default"), DEFAULT_POINTS)
    return DEFAULT_POINTS if n is None else n


def points_for_build(settings: Optional[dict], build: Optional[dict]) -> int:
    """The build's own value if it has one, else the dashboard default."""
    raw = (build or {}).get("points")
    own = clamp_points(raw, None) if raw not in (None, "") else None
    return own if own is not None else default_points(settings)


def role_id(settings: Optional[dict]) -> str:
    rid = str((settings or {}).get("role_id") or "").strip()
    return rid if rid.isdigit() else ""


def may_manage(settings: Optional[dict], member_role_ids: Iterable, is_admin: bool = False,
               is_manage_guild: bool = False, bypass: bool = False) -> bool:
    """Who may run the schematic commands: the server owner (`bypass`) and members with the
    picked role. Discord's Administrator / Manage Server are NOT a bypass (pass False for them);
    the arguments stay so older callers keep working. With no role set, only the owner counts."""
    if bypass or is_admin or is_manage_guild:
        return True
    rid = role_id(settings)
    return bool(rid) and rid in {str(r) for r in member_role_ids}


def top_points(db, guild_id, limit: int = LEADERBOARD_SIZE) -> list:
    """[(user_id, points, schematic_count)] best first. Ties: more schematics, then lower user id (stable)."""
    pipeline = [
        {"$match": {"guild_id": str(guild_id), "status": "posted", "points": {"$gt": 0},
                    "awarded_to": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$awarded_to", "points": {"$sum": "$points"}, "count": {"$sum": 1}}},
    ]
    rows = [(str(d["_id"]), int(d["points"]), int(d["count"])) for d in db["schematics"].aggregate(pipeline)]
    rows.sort(key=lambda r: (-r[1], -r[2], r[0]))
    return rows[:max(1, int(limit))]


def render_leaderboard(rows: list) -> str:
    """Embed description: rank, member (a mention, which never pings inside an embed) and points."""
    if not rows:
        return "Nobody has points yet. Post a schematic to get on the board."
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = []
    for i, (uid, pts, count) in enumerate(rows, 1):
        lines.append(f"{medals.get(i, f'`{i}.`')} <@{uid}> — **{pts:,}** pts · {count} schematic{'s' if count != 1 else ''}")
    return "\n".join(lines)


def reset_points(db, guild_id) -> int:
    """Set every schematic's points to 0 (schematics are kept). Returns how many records changed."""
    return db["schematics"].update_many(
        {"guild_id": str(guild_id), "points": {"$gt": 0}}, {"$set": {"points": 0}}).modified_count


# ---------------------------------------------------------------------------
# Forwarded text: title, description and the file's ORIGINAL serial number
# ---------------------------------------------------------------------------
# Our records have their own SN (the number the registry hands out: SN #1, #2, ...). A schematic
# that is forwarded in may already carry a serial number from somewhere else ("SN 123", "S/N: 45",
# "#7 | Castle", or a card posted by this very registry). That is a DIFFERENT number: we keep it
# in its own field (original_sn), take it out of the title, and never use it as ours.
_SN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:s\s*/\s*n|sn|serial(?:\s*(?:no\.?|number|num|#))?)\s*[#:.\-_]*\s*(\d{1,10})(?!\d)")
_LEAD_NUM_RE = re.compile(r"^[#\u2116]\s*(\d{1,10})(?![\w])")
_EDGE = " \t-\u2013\u2014\u00b7|:\u2022.,\U0001F5BC\ufe0f"
TITLE_MAX = 200
DESC_MAX = 4000


def _plain(line: str) -> str:
    """One line without markdown noise (**bold**, `code`, '# heading'), ends trimmed."""
    line = line.replace("*", "").replace("`", "")
    line = re.sub(r"^\s*#{1,3}\s+", "", line)
    return line.strip(_EDGE)


def _tidy(text: str) -> str:
    return re.sub(r"\s{2,}", " ", text).strip(_EDGE)


def split_sn(line: str):
    """(original_sn, title_without_it) for one line. original_sn is "" when there is none."""
    t = _plain(line)
    m = _SN_RE.search(t)
    if m:
        return m.group(1), _tidy(t[:m.start()] + " " + t[m.end():])
    m = _LEAD_NUM_RE.match(t)
    if m:
        return m.group(1), _tidy(t[m.end():])
    return "", _tidy(t)


def parse_forward_text(text: str, filename: str = "") -> dict:
    """Turn the text that came with a forwarded / posted build file into
    {title, description, original_sn}. The first line that still has words after the serial
    number is taken out becomes the title (the whole of it, up to TITLE_MAX); the lines after
    it are the description. No usable text -> the file name is the title."""
    stem = (filename or "").rsplit(".", 1)[0].strip()
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    original_sn, title, rest = "", "", []
    for i, ln in enumerate(lines):
        sn, clean = split_sn(ln)
        if sn and not original_sn:
            original_sn = sn
        if clean and not title:
            title, rest = clean, lines[i + 1:]
            break
    if not title:
        title = stem
    if not original_sn:                       # an SN written further down the text
        for ln in rest:
            m = _SN_RE.search(_plain(ln))
            if m:
                original_sn = m.group(1)
                break
    description = "\n".join(rest)
    if len(title) > TITLE_MAX:
        description = (title[TITLE_MAX:] + ("\n" + description if description else "")).strip()
        title = title[:TITLE_MAX].rstrip()
    return {"title": title or "Untitled", "description": description[:DESC_MAX],
            "original_sn": original_sn}
