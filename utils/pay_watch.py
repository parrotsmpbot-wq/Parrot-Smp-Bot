"""
Payment detection, reusing the EXISTING worker mechanism (the one Donut Network already runs).

1. Ask the worker to follow the RECEIVER in-game (`/follow-start`).
2. Poll the messages the worker reads while following (`/follow-events`).
3. Detect the payment confirmation line, which carries the payer, the receiver and the amount.
4. Match it against the pending payment (payer + receiver + amount).
5. Confirm the payment automatically when it matches.
6. Tell the worker to stop following (`/follow-stop`) so the account is free for the next one.

Nothing here assumes a payment succeeded because a balance changed: the match is on the exact
payer, the exact receiver and the amount within the server's own display rounding.

Safety:
- one payment at a time per receiver (a second customer's payment can't be credited to the first),
- one event line can complete only one order (an atomic claim on (session, event id)),
- timeouts, cancel and duplicate polling are all safe (the loop only ever moves `since` forward),
- every watch is recorded in `pay_verifications` (append-only) whether it matched or not.
"""
import asyncio
import math
import re
import time
from datetime import datetime, timezone

import aiohttp

from utils import mc_worker
from utils.log import get_logger

logger = get_logger(__name__)

WATCH_SECONDS = 5 * 60
POLL_GAP_SECONDS = 3
MAX_ACTIVE_WATCHES = 8

_ign_re = re.compile(r"^\.?[A-Za-z0-9_]{1,24}$")


def fmt_ign_ok(ign: str) -> bool:
    return bool(_ign_re.match((ign or "").strip()))


def parse_amount(text: str):
    """'10k' -> 10000, '1.5m' -> 1500000, '1,000' -> 1000. None if invalid."""
    m = re.fullmatch(r"\s*\$?\s*(\d[\d,]*(?:\.\d+)?)\s*([kmbt])?\s*", str(text).lower())
    if not m:
        return None
    mult = {"": 1, "k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}[m.group(2) or ""]
    val = round(float(m.group(1).replace(",", "")) * mult)
    return int(val) if val > 0 else None


def fmt_money(n: float) -> str:
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"${n / div:,.2f}{suf}"
    return f"${n:,.0f}"


def amount_matches(value: float, shown: float, res: float) -> bool:
    """Is `shown` something the server could display for a real payment of `value`?
    Compared in DISPLAY steps, never raw floats: an abbreviated amount has one decimal
    place (1.5m), so its display step is res/10; whole amounts (res == 1) are exact.
    The server truncates (1.56m -> '1.5m') or rounds up (1.45m -> '1.5m'), so a payment
    shows as floor(t) or round(t) of its step - never a full step below that."""
    if res <= 0:                       # exact display, no K/M/B suffix
        return abs(value - shown) < 1e-6
    step = 1.0 if res <= 1 else res / 10
    k = round(shown / step)            # the display step the server showed
    t = value / step
    return math.floor(t + 1e-9) == k or math.floor(t + 0.5) == k


# ---------------------------------------------------------------------------
# registry: one watch per receiver, across every flow (builds, refunds, payouts)
# ---------------------------------------------------------------------------
WATCHES: dict = {}                 # receiver lower -> PaymentWatch
_worker_lock = None
_worker_last = 0.0
WORKER_GAP = 1.0                   # seconds between worker console commands, across every flow


async def paced(fn, *args, **kwargs):
    """Run one worker command so that at least WORKER_GAP seconds pass between commands."""
    global _worker_lock, _worker_last
    if _worker_lock is None:
        _worker_lock = asyncio.Lock()
    async with _worker_lock:
        wait = _worker_last + WORKER_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            return await fn(*args, **kwargs)
        finally:
            _worker_last = time.monotonic()


def receiver_in_use(receiver: str, ignore=None) -> bool:
    """True if ANOTHER payment still needs the worker to follow this receiver."""
    r = (receiver or "").strip().lower().lstrip(".")
    for key, w in list(WATCHES.items()):
        if key != ignore and w.receiver_key == r:
            return True
    return False


async def release_follow(sid, receiver: str, ignore=None, who: str = "pay") -> bool:
    """Tell the worker to stop following `receiver` - unless another payment still needs it.
    Called the moment a payment is confirmed / cancelled / times out, in EVERY flow, so the
    account is free for the next payment. The worker only stops if it is still following that
    receiver, so calling it twice is harmless."""
    if receiver_in_use(receiver, ignore):
        return False
    if not sid:
        return False
    for attempt in range(3):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                await mc_worker.fetch_json(http, f"/follow-stop/{sid}", receiver=receiver)
            return True
        except Exception as e:
            logger.warning(f"{who}: follow-stop failed (try {attempt + 1}/3): {e}")
            await asyncio.sleep(1)
    return False


async def start_follow(sids, receiver: str, seconds: int):
    """(session_id, data) for the first worker account that starts following, else (None, error_code)."""
    err = "not_ready"
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        for sid in sids:
            try:
                data = await mc_worker.fetch_json(http, f"/follow-start/{sid}",
                                                   receiver=receiver, seconds=seconds + 30)
            except Exception as e:
                logger.warning(f"follow-start failed: {e}")
                err = "not_ready"
                continue
            if data.get("ok"):
                return sid, data
            err = data.get("error_code") or "error"
            logger.warning(f"follow-start: {err} - {data.get('error')}")
            if err != "not_ready":
                break
    return None, err


async def poll_events(session, sid, since: int):
    async with session.get(mc_worker.url(f"/follow-events/{sid}"), params={"since": since},
                           headers=mc_worker.headers()) as resp:
        return await resp.json(content_type=None)


# ---------------------------------------------------------------------------
# IGN cache (collection verified_igns): skip a lookup for a name we already know
# ---------------------------------------------------------------------------
async def _ign_seen(db, ign: str) -> bool:
    try:
        r = await db["verified_igns"].update_one(
            {"ign_lower": ign.lower()},
            {"$set": {"last_used_at": datetime.now(timezone.utc)}, "$inc": {"uses": 1}})
        return bool(r.matched_count)
    except Exception as e:
        logger.warning(f"verified ign cache read failed: {e}")
        return False


async def ign_remember(db, ign: str, source: str = "bot", added_by: str = "bot"):
    """Remember an IGN that was confirmed to exist. Never overwrites an existing entry."""
    if db is None:
        return
    try:
        await db["verified_igns"].update_one(
            {"ign_lower": ign.lower()},
            {"$setOnInsert": {"ign": ign, "source": source, "added_at": datetime.now(timezone.utc),
                              "added_by": added_by, "uses": 0}},
            upsert=True)
    except Exception as e:
        logger.warning(f"verified ign cache write failed: {e}")


# ---------------------------------------------------------------------------
# the watch itself
# ---------------------------------------------------------------------------
class PaymentWatch:
    """One pending payment. `run()` polls the worker and calls `on_result` exactly once."""

    def __init__(self, bot, *, guild_id, kind, ref, payer, receiver, amount,
                 seconds=WATCH_SECONDS, on_result=None, meta=None):
        self.bot = bot
        self.guild_id = guild_id
        self.kind = kind                    # "build" | "refund" | "payout" | ...
        self.ref = ref                      # ticket id / build id, for the audit trail
        self.payer = payer.strip()
        self.receiver = receiver.strip()
        self.amount = int(amount)
        self.seconds = int(seconds)
        self.on_result = on_result
        self.meta = meta or {}
        self.cancel = asyncio.Event()
        self.ends = time.time() + self.seconds
        self.sid = None
        self.status = "watching"            # watching | confirmed | timeout | cancelled | error
        self.raw = None
        self.near_misses = []
        self.misses = 0

    @property
    def receiver_key(self) -> str:
        return self.receiver.lower().lstrip(".")

    @property
    def payer_key(self) -> str:
        return self.payer.lower().lstrip(".")

    def cancel_now(self):
        self.cancel.set()

    async def run(self):
        """Follow, poll and finish. Always records the outcome in pay_verifications."""
        key = self.receiver_key
        try:
            await self._record("started")
            sids = await mc_worker.sessions(getattr(self.bot, "db", None))
            if not sids:
                self.status = "error"
                return await self._finish("no_session", {})
            sid, data = await paced(start_follow, sids, self.receiver, self.seconds)
            if not sid:
                self.status = "error"
                return await self._finish(data or "not_ready", {})
            self.sid = sid
            if getattr(self.bot, "db", None) is not None:
                await ign_remember(self.bot.db, self.receiver)
            logger.info(f"{self.kind}: following {self.receiver}; server said: {data.get('chat')}")
            await self._poll(int(data.get("last_id") or 0))
        finally:
            WATCHES.pop(key, None)
            await release_follow(self.sid, self.receiver, who=self.kind)

    async def _poll(self, since: int):
        near_misses = self.near_misses
        pl, rl = self.payer_key, self.receiver_key
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            while time.time() < self.ends:
                await asyncio.sleep(POLL_GAP_SECONDS)
                if self.cancel.is_set():
                    self.status = "cancelled"
                    return await self._finish("cancelled", {})
                try:
                    data = await poll_events(http, self.sid, since)
                except Exception as e:
                    self.misses += 1
                    logger.warning(f"{self.kind}: poll miss #{self.misses}: {e}")
                    continue
                if not isinstance(data, dict):
                    continue
                if not data.get("active", True) and not data.get("events"):
                    logger.warning(f"{self.kind}: the follow watch ended on the worker side.")
                    break
                for ev in data.get("events") or []:
                    try:
                        ev_id = int(ev["id"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    since = max(since, ev_id)
                    if str(ev.get("payer", "")).lower().lstrip(".") != pl or \
                            str(ev.get("receiver", "")).lower().lstrip(".") != rl:
                        continue
                    try:
                        shown = float(ev["value"])
                        res = float(ev["res"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not amount_matches(self.amount, shown, res):
                        near_misses.append(str(ev.get("raw") or ""))
                        logger.info(f"{self.kind}: {self.payer}->{self.receiver} payment seen but "
                                    f"amount differs: {ev.get('raw')} (wanted {self.amount})")
                        continue
                    if not await claim_event(self.bot, self.sid, ev_id, self):
                        logger.warning(f"{self.kind}: event {self.sid}:{ev_id} was already used.")
                        continue
                    logger.info(f"{self.kind} confirmed: {ev.get('raw')} (wanted {self.amount})")
                    self.status = "confirmed"
                    self.raw = str(ev.get("raw") or "")
                    return await self._finish("confirmed", ev)
        self.status = "timeout"
        return await self._finish("timeout", {})

    async def _finish(self, outcome: str, ev: dict):
        await self._record(outcome, ev)
        if self.on_result is not None:
            try:
                await self.on_result(self, outcome, ev)
            except Exception as e:
                logger.error(f"{self.kind}: the finish handler failed: {e}", exc_info=True)
        return outcome

    async def _record(self, outcome: str, ev: dict = None):
        """Append-only audit record: what was expected and how it ended."""
        db = getattr(self.bot, "db", None)
        if db is None:
            return
        ev = ev or {}
        doc = {
            "guild_id": str(self.guild_id),
            "kind": self.kind,
            "ref": str(self.ref) if self.ref is not None else None,
            "payer": self.payer,
            "receiver": self.receiver,
            "amount": self.amount,
            "session": self.sid,
            "event_id": ev.get("id"),
            "raw": ev.get("raw"),
            "outcome": outcome,
            "near_misses": self.near_misses[-5:],
            "misses": self.misses,
            "meta": self.meta,
            "at": datetime.now(timezone.utc),
        }
        try:
            await db["pay_verifications"].insert_one(doc)
        except Exception as e:
            logger.warning(f"{self.kind}: couldn't record the verification: {e}")


async def claim_event(bot, sid, event_id, watch) -> bool:
    """Atomically reserve one worker event line, so it can complete only ONE order."""
    db = getattr(bot, "db", None)
    if db is None:
        return True
    key = f"event:{sid}:{event_id}"
    try:
        await db["pay_verifications"].insert_one(
            {"_id": key, "kind": "claim", "session": sid, "event_id": event_id,
             "watch_kind": watch.kind, "watch_ref": str(watch.ref), "at": datetime.now(timezone.utc)})
        return True
    except Exception as e:
        logger.warning(f"event {key} already claimed: {e}")
        return False


async def start_watch(bot, **kwargs):
    """Create and run a watch: (ok, error_code, watch). One watch per receiver at a time."""
    receiver = (kwargs.get("receiver") or "").strip()
    key = receiver.lower().lstrip(".")
    if not mc_worker.configured():
        return False, "not_configured", None
    if key in WATCHES:
        return False, "busy_receiver", None
    if len(WATCHES) >= MAX_ACTIVE_WATCHES:
        return False, "too_many", None
    watch = PaymentWatch(bot, **kwargs)
    WATCHES[key] = watch
    asyncio.create_task(watch.run())
    return True, None, watch


async def check_ign(db, ign: str):
    """None if the IGN exists (or is already known), else an error code from the worker."""
    if db is not None and await _ign_seen(db, ign):
        return None
    sids = await mc_worker.sessions(db)
    if not sids:
        return "no_session"
    # The worker validates a name when it tries to follow it; a lookup costs one /follow,
    # so only do it for names we've never seen (the cache above covers the rest).
    sid, data = await paced(start_follow, sids, ign, 15)
    if sid:
        await release_follow(sid, ign, who="ign-check")
        if db is not None:
            await ign_remember(db, ign)
        return None
    return data or "error"
