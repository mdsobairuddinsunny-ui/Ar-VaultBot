import asyncio
import hashlib
import secrets
import time

import aiosqlite

from config import ADMIN_IDS, DB_PATH, KEY_PEPPER, OTTS

LIFETIME = 4102444800  # year 2100, used as "lifetime"
_db = None
_lock = asyncio.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  username TEXT,
  joined_at INTEGER,
  banned INTEGER DEFAULT 0,
  blocked INTEGER DEFAULT 0,
  warned INTEGER DEFAULT 0,
  premium_until INTEGER DEFAULT 0,
  languages TEXT DEFAULT 'bengali',
  otts TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS keys(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key_hash TEXT UNIQUE,
  hint TEXT,
  duration INTEGER,
  label TEXT,
  created_at INTEGER,
  used_by INTEGER,
  used_at INTEGER,
  revoked INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chats(
  chat_id INTEGER PRIMARY KEY,
  owner_id INTEGER,
  title TEXT,
  kind TEXT
);
CREATE TABLE IF NOT EXISTS shows(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT,
  ott TEXT,
  language TEXT,
  page_url TEXT DEFAULT '',
  yt_channel TEXT DEFAULT '',
  keywords TEXT DEFAULT '',
  active INTEGER DEFAULT 1,
  baselined INTEGER DEFAULT 0,
  last_ep INTEGER DEFAULT 0,
  UNIQUE(name, ott)
);
CREATE TABLE IF NOT EXISTS sent(
  show_id INTEGER,
  ctype TEXT,
  item_id TEXT,
  at INTEGER,
  PRIMARY KEY(show_id, ctype, item_id)
);
"""


async def init():
    global _db
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.execute("PRAGMA journal_mode=WAL")
    await _db.executescript(SCHEMA)
    await _db.commit()


async def q(sql, args=(), one=False):
    """Run a SELECT. Returns a list of dicts, or one dict (or None) if one=True."""
    async with _db.execute(sql, args) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    if one:
        return rows[0] if rows else None
    return rows


async def x(sql, args=()):
    """Run INSERT/UPDATE/DELETE. Returns the number of rows changed."""
    cur = await _db.execute(sql, args)
    await _db.commit()
    return cur.rowcount


async def scalar(sql, args=()):
    r = await q(sql, args, one=True)
    if not r:
        return 0
    return list(r.values())[0]


# ---------------- users ----------------
async def upsert_user(uid, username):
    await x(
        "INSERT INTO users(id, username, joined_at, otts) VALUES(?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username, blocked=0",
        (uid, username or "", int(time.time()), ",".join(OTTS)),
    )
    if uid in ADMIN_IDS:
        await x("UPDATE users SET premium_until=? WHERE id=?", (LIFETIME, uid))


async def get_user(uid):
    return await q("SELECT * FROM users WHERE id=?", (uid,), one=True)


def is_premium(u):
    return bool(u) and u["premium_until"] > time.time()


def remaining(until):
    if until >= LIFETIME:
        return "Lifetime"
    s = until - int(time.time())
    if s <= 0:
        return "Expired"
    d, r = divmod(s, 86400)
    h, r = divmod(r, 3600)
    return f"{d}d {h}h {r // 60}m"


async def extend_premium(uid, seconds):
    """seconds == 0 means lifetime. Returns the new expiry time, or None if no such user."""
    u = await get_user(uid)
    if not u:
        return None
    if seconds == 0:
        new = LIFETIME
    else:
        start = max(int(time.time()), u["premium_until"])
        new = min(start + seconds, LIFETIME)
    await x("UPDATE users SET premium_until=?, warned=0 WHERE id=?", (new, uid))
    return new


async def mark_unreachable(chat_id):
    """Called when Telegram says the user blocked the bot or the chat is gone."""
    if chat_id > 0:
        await x("UPDATE users SET blocked=1 WHERE id=?", (chat_id,))
    else:
        await x("DELETE FROM chats WHERE chat_id=?", (chat_id,))


# ---------------- keys ----------------
_ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _hash(k):
    return hashlib.sha256((KEY_PEPPER + k.strip().upper()).encode()).hexdigest()


async def create_keys(duration, count, label=""):
    """Makes keys like VAULT-7K2D-9QX4-M8LP. Only the hash is stored."""
    out = []
    for _ in range(count):
        parts = ["".join(secrets.choice(_ALPHA) for _ in range(4)) for _ in range(3)]
        key = "VAULT-" + "-".join(parts)
        await x(
            "INSERT INTO keys(key_hash, hint, duration, label, created_at) VALUES(?,?,?,?,?)",
            (_hash(key), key[-4:], duration, label, int(time.time())),
        )
        out.append(key)
    return out


async def redeem_key(uid, raw):
    """One key = one use = one Telegram account. Returns (ok, message)."""
    async with _lock:
        k = await q("SELECT * FROM keys WHERE key_hash=?", (_hash(raw),), one=True)
        if not k or k["revoked"]:
            return False, "❌ Invalid key."
        if k["used_by"]:
            return False, "❌ This key has already been used."
        n = await x(
            "UPDATE keys SET used_by=?, used_at=? WHERE id=? AND used_by IS NULL AND revoked=0",
            (uid, int(time.time()), k["id"]),
        )
        if n == 0:
            return False, "❌ This key has already been used."
        until = await extend_premium(uid, k["duration"])
        return True, f"✅ Key activated!\n⏳ Premium: <b>{remaining(until)}</b>"


async def list_keys(limit=25):
    return await q("SELECT * FROM keys ORDER BY id DESC LIMIT ?", (limit,))


# ---------------- shows and delivery ----------------
async def add_show(name, ott, language, page_url, yt_channel, keywords):
    """Returns True if added, False if this show already exists on this OTT."""
    n = await x(
        "INSERT OR IGNORE INTO shows(name, ott, language, page_url, yt_channel, keywords) "
        "VALUES(?,?,?,?,?,?)",
        (name, ott, language, page_url, yt_channel, keywords),
    )
    return n > 0


async def mark_sent(show_id, ctype, item_id):
    """Returns True only the first time. This is the duplicate guard."""
    n = await x(
        "INSERT OR IGNORE INTO sent(show_id, ctype, item_id, at) VALUES(?,?,?,?)",
        (show_id, ctype, item_id, int(time.time())),
    )
    return n > 0


async def recipients(language, ott):
    """All chat IDs (users and their linked channels/groups) that should get this alert."""
    cond = (
        "u.banned=0 AND u.blocked=0 AND u.premium_until>? "
        "AND (','||u.languages||',') LIKE ? AND (','||u.otts||',') LIKE ?"
    )
    args = (int(time.time()), f"%,{language},%", f"%,{ott},%")
    a = await q(f"SELECT u.id AS cid FROM users u WHERE {cond}", args)
    b = await q(
        f"SELECT c.chat_id AS cid FROM chats c JOIN users u ON u.id=c.owner_id WHERE {cond}",
        args,
    )
    return list(dict.fromkeys([r["cid"] for r in a] + [r["cid"] for r in b]))


async def stats():
    now = int(time.time())
    return {
        "users": await scalar("SELECT COUNT(*) FROM users"),
        "premium": await scalar("SELECT COUNT(*) FROM users WHERE premium_until>?", (now,)),
        "banned": await scalar("SELECT COUNT(*) FROM users WHERE banned=1"),
        "chats": await scalar("SELECT COUNT(*) FROM chats"),
        "shows": await scalar("SELECT COUNT(*) FROM shows WHERE active=1"),
        "keys_free": await scalar("SELECT COUNT(*) FROM keys WHERE used_by IS NULL AND revoked=0"),
        "sent": await scalar("SELECT COUNT(*) FROM sent WHERE at>?", (now - 86400,)),
                      }
