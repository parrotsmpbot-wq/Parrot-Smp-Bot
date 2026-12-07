"""
Payment log: every detected payment, force action, price change, delivery and payout.

The log is the record of truth for a disputed build ticket: it is append-only and is what the
audit page and `/bm recap` read. Nothing here decides anything - it only records.
"""
from datetime import datetime, timezone

from utils.log import get_logger

logger = get_logger(__name__)


async def log(db, guild_id, kind: str, ticket_id, line: str):
    """Append one line. Never raises: a log failure must not break a payment flow."""
    if db is None:
        return
    try:
        await db["pay_log"].insert_one({
            "guild_id": str(guild_id),
            "kind": str(kind),
            "ticket_id": str(ticket_id) if ticket_id is not None else None,
            "line": str(line)[:500],
            "at": datetime.now(timezone.utc),
        })
    except Exception as e:
        logger.warning(f"pay log write failed: {e}")


async def recent(db, guild_id, limit: int = 25) -> list:
    if db is None:
        return []
    try:
        return [d async for d in db["pay_log"].find({"guild_id": str(guild_id)})
                .sort("at", -1).limit(limit)]
    except Exception as e:
        logger.warning(f"pay log read failed: {e}")
        return []
