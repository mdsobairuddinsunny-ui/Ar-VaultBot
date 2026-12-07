import asyncio
import html
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone

import db
import postformat
import sender
import sources
from config import HOT, HOT_INTERVAL, IDLE_INTERVAL, MAX_AGE_HOURS

log = logging.getLogger("sched")
IST = timezone(timedelta(hours=5, minutes=30))

health = {}          # source name -> status, shown by /health
_next = {}           # show id -> next check time
_inflight = set()    # show ids being checked right now
_tasks = set()       # keeps background tasks alive
_sem = asyncio.Semaphore(6)   # be polite to OTT servers

_HOT = {}
for _ott, _windows in HOT.items():
    _HOT[_ott] = [
        (datetime.strptime(a, "%H:%M").time(), datetime.strptime(b, "%H:%M").time())
        for a, b in _windows
    ]


def spawn(coro):
    """Runs a coroutine in the background."""
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


# ---------------- health ----------------
def _entry(key):
    return health.setdefault(key, {"fails": 0, "ok": 0, "err": "", "alert": 0})


def _good(key):
    h = _entry(key)
    h["ok"] = time.time()
    h["fails"] = 0


def _bad(key, err):
    h = _entry(key)
    h["fails"] += 1
    h["err"] = f"{type(err).__name__}: {err}"[:200]
    if h["fails"] >= 10 and time.time() - h["alert"] > 3600:
        h["alert"] = time.time()
        spawn(
            sender.notify_admins(
                f"⚠️ Source <b>{html.escape(key)}</b> is failing ({h['fails']} times in a row):\n"
                f"<code>{html.escape(h['err'])}</code>"
            )
        )


# ---------------- helpers ----------------
def _num(text):
    m = re.search(r"\d+", text or "")
    return int(m.group()) if m else None


def interval(show):
    """Seconds to wait before the next check of this show."""
    now = datetime.now(IST).time()
    hot = any(a <= now <= b for a, b in _HOT.get(show["ott"], []))
    base = HOT_INTERVAL if hot else IDLE_INTERVAL
    if not show["page_url"]:
        base = max(base, 60)   # YouTube-only shows do not need faster checks
    return base


# ---------------- checking one show ----------------
async def check_show(show):
    """Returns True if at least one source answered, False if all failed."""
    items = []
    ok = False

    if show["page_url"]:
        key = f"{show['ott']} page"
        try:
            items += await sources.fetch_page(show)
            ok = True
            _good(key)
        except Exception as e:
            _bad(key, e)

    if show["yt_channel"]:
        try:
            items += await sources.fetch_youtube(show)
            ok = True
            _good("YouTube")
        except Exception as e:
            _bad("YouTube", e)

    if not ok:
        return False

    # First check of a new show: remember what exists, send nothing
    if not show["baselined"]:
        for it in items:
            await db.mark_sent(show["id"], it.ctype, it.item_id)
        nums = [
            n for it in items
            if it.ctype == "episode" and (n := _num(it.episode_number))
        ]
        await db.x(
            "UPDATE shows SET baselined=1, last_ep=? WHERE id=?",
            (max(nums, default=0), show["id"]),
        )
        log.info("baselined %s with %d existing items", show["name"], len(items))
        return True

    cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_AGE_HOURS)
    fresh = [it for it in items if it.release_dt >= cutoff]
    fresh.sort(key=lambda i: i.release_dt)

    for it in fresh:
        n = _num(it.episode_number)
        if it.ctype == "episode" and n and n <= show["last_ep"]:
            # not newer than what was already sent, so skip it silently
            await db.mark_sent(show["id"], it.ctype, it.item_id)
            continue
        if await db.mark_sent(show["id"], it.ctype, it.item_id):
            if it.ctype == "episode" and n:
                await db.x(
                    "UPDATE shows SET last_ep=MAX(last_ep, ?) WHERE id=?",
                    (n, show["id"]),
                )
            log.info("NEW %s | %s | %s", show["name"], it.ctype, it.title[:60])
            spawn(announce(show, it))
    return True


async def announce(show, it):
    """Gets the thumbnail, builds the notification and sends it to everyone who wants it."""
    try:
        img = await sender.get_thumbnail(it.thumbs, show["id"])
        if img is None:
            log.warning("no proper thumbnail for %s, sending text only", show["name"])
        recipients = await db.recipients(show["language"], show["ott"])
        if not recipients:
            return
        caption, markup = postformat.build(it, show)
        delivered = await sender.fan_out(recipients, caption, markup, img)
        log.info(
            "sent %s | %s to %d of %d chats",
            show["name"], it.ctype, delivered, len(recipients),
        )
    except Exception:
        log.exception("announce failed for %s", show["name"])


# ---------------- main loop ----------------
async def _guarded(show):
    ok = False
    try:
        async with _sem:
            ok = await check_show(show)
    except Exception:
        log.exception("check failed for %s", show["name"])
    finally:
        _inflight.discard(show["id"])
    base = interval(show)
    wait = base if ok else min(600, base * 2)
    _next[show["id"]] = time.monotonic() + wait + random.uniform(0, 3)


async def run():
    """Checks every active show on its own schedule, forever."""
    while True:
        try:
            now = time.monotonic()
            for s in await db.q("SELECT * FROM shows WHERE active=1"):
                if s["id"] in _inflight:
                    continue
                if _next.get(s["id"], 0) > now:
                    continue
                _inflight.add(s["id"])
                spawn(_guarded(s))
        except Exception:
            log.exception("scheduler loop error")
        await asyncio.sleep(2)


# ---------------- premium expiry and cleanup ----------------
async def _dm(uid, text):
    try:
        await sender.tg("sendMessage", {"chat_id": str(uid), "text": text, "parse_mode": "HTML"})
    except Exception:
        pass


async def expiry_loop():
    last_cleanup = 0
    while True:
        try:
            now = int(time.time())

            soon = await db.q(
                "SELECT id FROM users WHERE premium_until>? AND premium_until<? AND warned<1",
                (now, now + 86400),
            )
            for u in soon:
                await _dm(
                    u["id"],
                    "⏰ Your Vault premium expires in <b>less than 24 hours</b>.\n"
                    "Send a new key with /redeem to continue.",
                )
                await db.x("UPDATE users SET warned=1 WHERE id=?", (u["id"],))

            gone = await db.q(
                "SELECT id FROM users WHERE premium_until>0 AND premium_until<=? AND warned<2",
                (now,),
            )
            for u in gone:
                await _dm(
                    u["id"],
                    "⌛ Your Vault premium has expired. Notifications are paused.\n"
                    "Use /redeem with a new key to continue.",
                )
                await db.x("UPDATE users SET warned=2 WHERE id=?", (u["id"],))

            if now - last_cleanup > 86400:
                last_cleanup = now
                await db.x("DELETE FROM sent WHERE at<?", (now - 30 * 86400,))
        except Exception:
            log.exception("expiry loop error")
        await asyncio.sleep(60)
