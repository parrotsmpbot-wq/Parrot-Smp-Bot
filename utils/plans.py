"""
Plan tiers and limits for the public landing page + the /admin Plans table.

A plan is a name + a set of limits. The bot owner sets the list on /admin
-> Plans; the public landing page reads it from /api/public-plans (cached
30s). The owner / worker IDs are always unlimited and have no plan row.

Plan rows are stored in bot_settings {_id: "plans"}:
    {"plans": [
        {"name": "Free",  "price": 0, "interval": "month",
         "limits": {"guilds": 1, "tickets_per_month": 100, "ai_chat": False, ...},
         "highlighted": False, "tagline": "For trying things out",
         "buy_url": ""},
        {"name": "Pro",   "price": 5, "interval": "month",
         "limits": {"guilds": 5, "tickets_per_month": 1000, "ai_chat": True, ...},
         "highlighted": True, "tagline": "For active servers",
         "buy_url": "https://..."},
    ]}
"""
DEFAULT_PLANS = [
    {
        "name": "Free",
        "price": 0,
        "interval": "month",
        "tagline": "For trying things out",
        "highlighted": False,
        "buy_url": "",
        "limits": {
            "guilds": 1,
            "tickets_per_month": 100,
            "ai_chat": False,
            "ai_web_search": False,
            "market": True,
            "builds": True,
        },
    },
    {
        "name": "Pro",
        "price": 5,
        "interval": "month",
        "tagline": "For active servers",
        "highlighted": True,
        "buy_url": "",
        "limits": {
            "guilds": 5,
            "tickets_per_month": 1000,
            "ai_chat": True,
            "ai_web_search": True,
            "market": True,
            "builds": True,
        },
    },
]

COLLECTION = "bot_settings"
DOC_ID = "plans"


def _normalize_plan(p: dict) -> dict:
    return {
        "name": str(p.get("name") or "").strip()[:40] or "Untitled",
        "price": float(p.get("price") or 0),
        "interval": (p.get("interval") or "month").strip()[:10],
        "tagline": str(p.get("tagline") or "").strip()[:120],
        "highlighted": bool(p.get("highlighted", False)),
        "buy_url": str(p.get("buy_url") or "").strip()[:300],
        "limits": {
            "guilds": int(p.get("limits", {}).get("guilds") or 0),
            "tickets_per_month": int(p.get("limits", {}).get("tickets_per_month") or 0),
            "ai_chat": bool(p.get("limits", {}).get("ai_chat", False)),
            "ai_web_search": bool(p.get("limits", {}).get("ai_web_search", False)),
            "market": bool(p.get("limits", {}).get("market", True)),
            "builds": bool(p.get("limits", {}).get("builds", True)),
        },
    }


def get_plans(db) -> list:
    """Sync PyMongo read (used by the dashboard)."""
    doc = db[COLLECTION].find_one({"_id": DOC_ID}) or {}
    plans = doc.get("plans") or []
    if not plans:
        return list(DEFAULT_PLANS)
    return [_normalize_plan(p) for p in plans]


def set_plans(db, plans: list) -> None:
    db[COLLECTION].update_one(
        {"_id": DOC_ID},
        {"$set": {"plans": [_normalize_plan(p) for p in plans]}},
        upsert=True,
    )


def get_plan_for_user(db, user_id: str) -> dict | None:
    """The plan row for a signed-in user (None = no plan = Free / owner)."""
    doc = db["users"].find_one({"_id": str(user_id)}) or {}
    plan_name = doc.get("plan")
    if not plan_name:
        return None
    for p in get_plans(db):
        if p["name"] == plan_name:
            return p
    return None
