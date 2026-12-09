"""
Per-user memory for the AI chat assistant.

Each user gets a small rolling memory of facts they told the AI to remember
plus a short summary of their last few conversations. Stored in the
`ai_memory` collection. Memory is per-guild AND per-user: someone's memory
in one server is not visible in another.

A user can hold at most MAX_FACTS facts (oldest dropped) and MAX_TURNS of
recent conversation summary. The AI can also forget a fact by id.
"""
import time
from datetime import datetime

from database.mongo import get_db

from utils.log import get_logger
logger = get_logger(__name__)

MAX_FACTS = 30          # per user, per guild
MAX_TURNS = 30          # conversation turns kept (user + assistant, incl. actions run)
MAX_FACT_LEN = 400
MEMORY_TTL_DAYS = 60    # facts older than this with no reads are pruned


def _col():
    return get_db()["ai_memory"]


async def list_facts(guild_id: int, user_id: int) -> list:
    """All remembered facts for this user in this guild, newest first."""
    cur = _col().find(
        {"guild_id": str(guild_id), "user_id": str(user_id), "kind": "fact"},
        projection={"_id": 0, "id": 1, "text": 1, "ts": 1},
    ).sort("ts", -1).limit(MAX_FACTS)
    return [doc async for doc in cur]


async def add_fact(guild_id: int, user_id: int, text: str) -> dict | None:
    text = (text or "").strip()
    if not text:
        return None
    if len(text) > MAX_FACT_LEN:
        text = text[:MAX_FACT_LEN]
    # Cap: drop the oldest when we're at the limit
    existing = await list_facts(guild_id, user_id)
    if len(existing) >= MAX_FACTS:
        # delete by oldest ts (lowest)
        oldest_ts = min(d.get("ts", 0) for d in existing)
        await _col().delete_one(
            {"guild_id": str(guild_id), "user_id": str(user_id),
             "kind": "fact", "ts": oldest_ts}
        )
    doc = {
        "guild_id": str(guild_id),
        "user_id": str(user_id),
        "kind": "fact",
        "id": f"f{int(time.time() * 1000)}",
        "text": text,
        "ts": time.time(),
        "created_at": datetime.utcnow(),
    }
    await _col().insert_one(doc)
    return doc


async def forget_fact(guild_id: int, user_id: int, fact_id: str) -> bool:
    res = await _col().delete_one(
        {"guild_id": str(guild_id), "user_id": str(user_id),
         "kind": "fact", "id": fact_id}
    )
    return res.deleted_count > 0


async def clear_all(guild_id: int, user_id: int) -> int:
    res = await _col().delete_many(
        {"guild_id": str(guild_id), "user_id": str(user_id)}
    )
    return res.deleted_count


async def push_turn(guild_id: int, user_id: int, role: str, text: str) -> None:
    """Append a short turn (user or assistant) to the rolling conversation log."""
    text = (text or "").strip()
    if not text:
        return
    if len(text) > 1800:
        text = text[:1800]
    await _col().insert_one({
        "guild_id": str(guild_id),
        "user_id": str(user_id),
        "kind": "turn",
        "role": role,
        "text": text,
        "ts": time.time(),
        "created_at": datetime.utcnow(),
    })
    # Trim: keep only the last MAX_TURNS
    cur = _col().find(
        {"guild_id": str(guild_id), "user_id": str(user_id), "kind": "turn"},
        projection={"_id": 1},
    ).sort("ts", -1).skip(MAX_TURNS)
    ids = [doc["_id"] async for doc in cur]
    if ids:
        await _col().delete_many({"_id": {"$in": ids}})


async def recent_turns(guild_id: int, user_id: int) -> list:
    cur = _col().find(
        {"guild_id": str(guild_id), "user_id": str(user_id), "kind": "turn"},
        projection={"_id": 0, "role": 1, "text": 1},
    ).sort("ts", -1).limit(MAX_TURNS)
    out = [doc async for doc in cur]
    out.reverse()
    return out


async def recent_turn_messages(guild_id: int, user_id: int, limit: int = 16) -> list:
    """The person's last turns as real chat messages (user / assistant), oldest first, so
    the model sees the conversation exactly as it happened - including what it answered
    and which commands it ran."""
    cur = _col().find(
        {"guild_id": str(guild_id), "user_id": str(user_id), "kind": "turn"},
        projection={"_id": 0, "role": 1, "text": 1},
    ).sort("ts", -1).limit(limit)
    out = [{"role": "assistant" if d.get("role") == "assistant" else "user", "content": d["text"]}
           async for d in cur]
    out.reverse()
    return out


async def memory_block(guild_id: int, user_id: int, include_turns: bool = False) -> str:
    """Facts the person asked the AI to remember (the conversation itself is sent as real
    chat messages by recent_turn_messages; pass include_turns=True for the old text form)."""
    facts = await list_facts(guild_id, user_id)
    parts = []
    if facts:
        parts.append("Things you remember about this person (id in brackets, for forget):")
        for f in facts:
            parts.append(f"- [{f['id']}] {f['text']}")
    if include_turns:
        turns = await recent_turns(guild_id, user_id)
        if turns:
            parts.append("Recent conversation:")
            for t in turns:
                who = "Them" if t.get("role") == "user" else "You"
                parts.append(f"{who}: {t['text']}")
    return "\n".join(parts) if parts else ""
