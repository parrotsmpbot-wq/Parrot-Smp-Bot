"""
Schematic points + leaderboard logic (no Discord objects, so it is easy to test).

Settings live in the existing `schematic_settings` doc ({_id: guild_id, pairs: [...]}) as extra fields:
  points_default          int   points per schematic when a pair has no override (default 10)
  role_id                 str   role that may forward / edit / delete schematics ("" = the server owner only)
Each pair may carry `points` (int or missing/None = use the default).

Each `schematics` record carries, from the moment it is posted:
  points       int   points this schematic is worth (0 = none)
  awarded_to   str   Discord ID of the staff member who forwarded it ("" = nobody, e.g. "Add by hand")
Deleting a record removes its points automatically. Editing never changes points.
"""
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


def points_for_pair(settings: Optional[dict], pair: Optional[dict]) -> int:
    """The pair's own value if it has one, else the dashboard default."""
    own = clamp_points((pair or {}).get("points"), None) if (pair or {}).get("points") not in (None, "") else None
    return own if own is not None else default_points(settings)


def role_id(settings: Optional[dict]) -> str:
    rid = str((settings or {}).get("role_id") or "").strip()
    return rid if rid.isdigit() else ""


def may_manage(settings: Optional[dict], member_role_ids: Iterable, is_admin: bool = False,
               is_manage_guild: bool = False, bypass: bool = False) -> bool:
    """The owner-bypass always counts (and `is_admin` / `is_manage_guild` if a caller passes True; this bot
    passes False for both); otherwise the member needs the picked role. With no role set only the bypass counts."""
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
