"""
Read-only live data the AI can pull about the server it's chatting in.

Everything here is non-mutating and tolerant of missing config: if a feature
isn't set up, the AI gets an empty list / a short note, never an exception.

Used by utils/ai_tools.py to feed the LLM tool results.
"""
import re

from database import models
from database.mongo import get_db

from utils.log import get_logger
logger = get_logger(__name__)


def _safe_ign(ign) -> str:
    return (ign or "").strip() or "(unset)"


async def server_summary(guild_id: int) -> dict:
    """A short, structured snapshot of this server's setup."""
    settings = await models.get_guild_settings(guild_id)
    out: dict = {
        "guild_id": str(guild_id),
        "prefix": settings.get("prefix", "/"),
        "tickets": await _ticket_summary(guild_id, settings),
        "vouches": await _vouches_summary(guild_id, settings),
        "builds": await _builds_summary(guild_id),
        "market": await _market_summary(guild_id),
        "leveling": await _leveling_summary(guild_id),
    }
    return out


async def _ticket_summary(guild_id: int, settings: dict) -> dict:
    try:
        open_count = await models.tickets_col().count_documents(
            {"guild_id": str(guild_id), "closed_at": None}
        )
        types_count = await models.ticket_types_col().count_documents(
            {"guild_id": str(guild_id)}
        )
        return {
            "open": open_count,
            "types_configured": types_count,
            "category_id": settings.get("tickets", {}).get("category_id"),
        }
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:120]}


async def _vouches_summary(guild_id: int, settings: dict) -> dict:
    try:
        positive = await models.vouches_col().count_documents(
            {"guild_id": str(guild_id), "type": "vouch"}
        )
        negative = await models.vouches_col().count_documents(
            {"guild_id": str(guild_id), "type": "devouch"}
        )
        scammers = await models.scammers_col().count_documents(
            {"guild_id": str(guild_id)}
        )
        return {"vouches": positive, "devouches": negative, "scammers_listed": scammers}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:120]}


async def _builds_summary(guild_id: int) -> dict:
    try:
        db = get_db()
        gid = str(guild_id)
        open_tickets = await db["build_tickets"].count_documents({"guild_id": gid, "status": "open"})
        offered = await db["builds"].count_documents({"guild_id": gid, "active": {"$ne": False}})
        bset = await db["build_settings"].find_one({"_id": gid}) or {}
        return {
            "builds_offered": offered,
            "open_build_tickets": open_tickets,
            "fee_percent": bset.get("fee_percent", 15),
            "price_per_block": bset.get("price_per_block", 0),
            "receiver_ign": bset.get("receiver_ign") or None,
        }
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:120]}


async def _market_summary(guild_id: int) -> dict:
    try:
        listings = await get_db()["market_listings"].count_documents(
            {"guild_id": str(guild_id), "status": "open"}
        )
        deals = await get_db()["market_deals"].count_documents(
            {"guild_id": str(guild_id), "status": {"$in": ["pending", "escrow"]}}
        )
        cfg = await get_db()["market_settings"].find_one({"_id": str(guild_id)}) or {}
        return {
            "open_listings": listings,
            "active_deals": deals,
            "middleman_role_id": cfg.get("middleman_role_id"),
            "fee_pct": cfg.get("fee_pct"),
        }
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:120]}


async def _leveling_summary(guild_id: int) -> dict:
    try:
        top_cur = get_db()["levels"].find({"guild_id": str(guild_id)}).sort("xp", -1).limit(5)
        top = [{"user_id": d.get("user_id"), "xp": d.get("xp", 0)} async for d in top_cur]
        return {"top_5_xp": top}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:120]}


async def open_tickets(guild_id: int, only_user_id: int = None) -> list:
    """Open tickets in this server, newest first, capped at 25. With only_user_id, just the
    tickets that person opened or claimed (what a non-owner is allowed to see)."""
    q = {"guild_id": str(guild_id), "closed_at": None}
    if only_user_id is not None:
        ids = [str(only_user_id), int(only_user_id)]
        q["$or"] = [{"opener_id": {"$in": ids}}, {"claimed_by": {"$in": ids}}]
    cur = models.tickets_col().find(
        q,
        projection={"_id": 0, "ticket_id": 1, "type": 1, "opener_id": 1,
                    "channel_id": 1, "claimed_by": 1, "subject": 1, "priority": 1},
    ).sort("opened_at", -1).limit(25)
    return [doc async for doc in cur]


async def market_listings(guild_id: int) -> list:
    """Open market listings, newest first, capped at 25."""
    cur = get_db()["market_listings"].find(
        {"guild_id": str(guild_id), "status": "open"},
        projection={"_id": 0, "listing_id": 1, "seller_id": 1, "item": 1,
                    "price": 1, "currency": 1, "created_at": 1},
    ).sort("created_at", -1).limit(25)
    return [doc async for doc in cur]


async def schematic_records(guild_id: int, query: str = "", limit: int = 15) -> dict:
    """The schematic registry: recent records (newest first) and the points board. `query` is
    an SN number (ours), an original SN, or words from the title / creator / file name.
    "sn" is OUR number (what /schematic edit and /schematic delete take); "original_sn" is the
    serial number the file arrived with, which is a different thing."""
    db = get_db()
    q = {"guild_id": str(guild_id), "status": "posted"}
    query = (query or "").strip().lstrip("#")
    if query.lower().startswith("sn"):
        query = query[2:].strip().lstrip("#").strip()
    if query:
        if query.isdigit():
            q["$or"] = [{"number": int(query)}, {"original_sn": query}]
        else:
            rx = {"$regex": re.escape(query[:60]), "$options": "i"}
            q["$or"] = [{"title": rx}, {"creator": rx}, {"filename": rx}]
    cur = db["schematics"].find(
        q, projection={"_id": 0, "number": 1, "title": 1, "creator": 1, "original_sn": 1,
                       "points": 1, "awarded_to": 1, "filename": 1, "description": 1},
    ).sort("number", -1).limit(max(1, min(int(limit), 25)))
    records = []
    async for d in cur:
        records.append({
            "sn": d.get("number"), "title": d.get("title"), "creator": d.get("creator") or "",
            "original_sn": d.get("original_sn") or "", "points": d.get("points", 0),
            "forwarded_by_id": d.get("awarded_to"), "file": d.get("filename"),
            "description": (d.get("description") or "")[:200],
        })
    board_cur = db["schematics"].aggregate([
        {"$match": {"guild_id": str(guild_id), "status": "posted", "points": {"$gt": 0},
                    "awarded_to": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$awarded_to", "points": {"$sum": "$points"}, "count": {"$sum": 1}}},
        {"$sort": {"points": -1, "count": -1}}, {"$limit": 10},
    ])
    board = [{"user_id": d["_id"], "points": d["points"], "schematics": d["count"]} async for d in board_cur]
    return {"records": records, "leaderboard": board,
            "note": "sn is OUR number (use it for /schematic edit and delete). original_sn is the "
                    "number the file already had when it was forwarded - never use it as sn."}
