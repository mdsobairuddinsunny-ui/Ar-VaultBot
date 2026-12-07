import asyncio
import html
import logging
import re
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
)

import db
import postformat
import scheduler
import sender
import sources
import addshow
from config import ADMIN_IDS, BOT_TOKEN, LANGS, OTTS, VERSION

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)

user = Router()
admin = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

KEY_RE = r"(?i)^\s*VAULT(-[A-Z0-9]{4}){3}\s*$"
_fails = {}   # user id -> (wrong attempts, first attempt time)
UNITS = {"h": 3600, "d": 86400, "w": 604800, "m": 2592000, "y": 31536000}


# ---------------- small helpers ----------------
def parse_duration(s):
    s = s.lower()
    if s in ("life", "lifetime", "forever"):
        return 0
    m = re.fullmatch(r"(\d+)([hdwmy])", s)
    if not m:
        return None
    return int(m[1]) * UNITS[m[2]]


def dur_label(sec):
    if sec == 0:
        return "Lifetime"
    for u, n in (("y", 31536000), ("m", 2592000), ("w", 604800), ("d", 86400), ("h", 3600)):
        if sec % n == 0:
            return f"{sec // n}{u}"
    return f"{sec}s"


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def cut(text, limit=3900):
    """Keeps a message under Telegram's size limit, cutting at a line end."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit("\n", 1)[0] + "\n..."


# =====================================================================
#                               USER
# =====================================================================
async def need_premium(m: Message):
    """Returns the user row if allowed, otherwise replies and returns None."""
    await db.upsert_user(m.from_user.id, m.from_user.username)
    u = await db.get_user(m.from_user.id)
    if u["banned"]:
        await m.answer("🚫 You are banned from this bot.")
        return None
    if not db.is_premium(u):
        await m.answer("🔒 Premium only. Get a key from the admin, then send it here with /redeem KEY")
        return None
    return u


@user.message(CommandStart())
async def start(m: Message):
    await db.upsert_user(m.from_user.id, m.from_user.username)
    u = await db.get_user(m.from_user.id)
    if u["banned"]:
        return await m.answer("🚫 You are banned from this bot.")
    text = (
        f"💚 <b>Vault Notifier Bot {VERSION}</b>\n\n"
        "Instant OTT serial, spoiler, promo and trailer alerts with HD thumbnails.\n\n"
    )
    if db.is_premium(u):
        text += (
            f"⏳ Premium: <b>{db.remaining(u['premium_until'])}</b>\n\n"
            "/settings : choose languages and OTTs\n"
            "/addchannel : send alerts to your channel\n"
            "/linkgroup : send alerts to a group\n"
            "/status : your plan"
        )
    else:
        text += "🔒 Send your key like this:\n<code>/redeem VAULT-XXXX-XXXX-XXXX</code>"
    await m.answer(text)


@user.message(Command("help"))
async def user_help(m: Message):
    await m.answer(
        "<b>Commands</b>\n"
        "/start : welcome\n"
        "/redeem KEY : activate premium\n"
        "/settings : languages and OTTs\n"
        "/addchannel : link a channel\n"
        "/linkgroup : link a group (send it inside the group)\n"
        "/unlink : remove a linked chat\n"
        "/status : your plan"
    )


@user.message(Command("status"))
async def status(m: Message):
    await db.upsert_user(m.from_user.id, m.from_user.username)
    u = await db.get_user(m.from_user.id)
    await m.answer(
        f"👤 ID: <code>{u['id']}</code>\n"
        f"⏳ Premium: <b>{db.remaining(u['premium_until'])}</b>\n"
        f"🌐 Languages: {u['languages'] or 'none'}\n"
        f"📺 OTTs: {u['otts'] or 'none'}"
    )


async def _redeem(m: Message, key):
    await db.upsert_user(m.from_user.id, m.from_user.username)
    u = await db.get_user(m.from_user.id)
    if u["banned"]:
        return await m.answer("🚫 You are banned from this bot.")
    cnt, t0 = _fails.get(m.from_user.id, (0, time.time()))
    if time.time() - t0 > 600:
        cnt, t0 = 0, time.time()
    if cnt >= 5:
        return await m.answer("⏳ Too many wrong attempts. Try again in 10 minutes.")
    ok, msg = await db.redeem_key(m.from_user.id, key)
    if not ok:
        _fails[m.from_user.id] = (cnt + 1, t0)
    await m.answer(msg)


@user.message(Command("redeem"))
async def redeem_cmd(m: Message, command: CommandObject):
    if not command.args:
        return await m.answer("Usage: <code>/redeem VAULT-XXXX-XXXX-XXXX</code>")
    await _redeem(m, command.args)


@user.message(F.text.regexp(KEY_RE))
async def redeem_plain(m: Message):
    await _redeem(m, m.text)


# ---------------- settings ----------------
def settings_kb(u):
    langs = set(filter(None, u["languages"].split(",")))
    otts = set(filter(None, u["otts"].split(",")))
    rows, row = [], []
    for k, label in LANGS.items():
        mark = "✅ " if k in langs else "▫️ "
        row.append(btn(mark + label.split(" (")[0], f"set:lang:{k}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("✅ All languages", "set:lang:ALL"), btn("🧹 Clear", "set:lang:NONE")])
    for i in range(0, len(OTTS), 2):
        rows.append([
            btn(("✅ " if o in otts else "▫️ ") + o, f"set:ott:{o}")
            for o in OTTS[i:i + 2]
        ])
    rows.append([btn("✅ All OTTs", "set:ott:ALL"), btn("🧹 Clear", "set:ott:NONE")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@user.message(Command("settings"))
async def settings(m: Message):
    u = await need_premium(m)
    if u:
        await m.answer(
            "⚙️ <b>Settings</b>\n"
            "Choose the languages and OTTs you want alerts for.\n"
            "Your linked channels and groups use these same settings.",
            reply_markup=settings_kb(u),
        )


@user.callback_query(F.data.startswith("set:"))
async def on_set(cb: CallbackQuery):
    _, kind, val = cb.data.split(":")
    u = await db.get_user(cb.from_user.id)
    if not u or u["banned"] or not db.is_premium(u):
        return await cb.answer("Premium required", show_alert=True)
    if kind == "lang":
        col, universe = "languages", list(LANGS)
    else:
        col, universe = "otts", list(OTTS)
    cur = set(filter(None, u[col].split(",")))
    if val == "ALL":
        cur = set(universe)
    elif val == "NONE":
        cur = set()
    elif val in universe:
        cur ^= {val}
    else:
        return await cb.answer()
    await db.x(f"UPDATE users SET {col}=? WHERE id=?", (",".join(sorted(cur)), cb.from_user.id))
    u = await db.get_user(cb.from_user.id)
    try:
        await cb.message.edit_reply_markup(reply_markup=settings_kb(u))
    except Exception:
        pass
    await cb.answer("Saved ✅")


# ---------------- channel and group linking ----------------
async def try_link(bot: Bot, uid, ref):
    count = await db.scalar("SELECT COUNT(*) FROM chats WHERE owner_id=?", (uid,))
    if count >= 5 and uid not in ADMIN_IDS:
        return "❌ Limit reached (5 chats). Remove one with /unlink."
    try:
        chat = await bot.get_chat(ref)
        me = await bot.get_me()
        bot_member = await bot.get_chat_member(chat.id, me.id)
        user_member = await bot.get_chat_member(chat.id, uid)
    except Exception:
        return "❌ Chat not found. Add the bot as an <b>admin</b> there first, then try again."
    if bot_member.status not in ("administrator", "creator"):
        return "❌ Make the bot an <b>admin</b> in that chat first."
    if chat.type == "channel" and not getattr(bot_member, "can_post_messages", False):
        return "❌ Give the bot the <b>Post Messages</b> permission."
    if user_member.status not in ("administrator", "creator"):
        return "❌ You must be an admin of that chat."
    await db.x(
        "INSERT OR REPLACE INTO chats(chat_id, owner_id, title, kind) VALUES(?,?,?,?)",
        (chat.id, uid, chat.title or "", chat.type),
    )
    name = html.escape(chat.title or str(chat.id))
    return f"✅ Linked <b>{name}</b>. It now receives alerts using your /settings."


@user.message(Command("addchannel"))
async def addchannel(m: Message, command: CommandObject, bot: Bot):
    if not await need_premium(m):
        return
    if not command.args:
        return await m.answer(
            "1) Add me as an admin in your channel (Post Messages ON).\n"
            "2) Then <b>forward any message from that channel here</b>,\n"
            "or send: <code>/addchannel @channelusername</code>"
        )
    ref = command.args.strip().replace("https://t.me/", "").replace("t.me/", "")
    if re.fullmatch(r"-?\d+", ref):
        ref = int(ref)
    elif not ref.startswith("@"):
        ref = "@" + ref
    await m.answer(await try_link(bot, m.from_user.id, ref))


@user.message(F.chat.type == "private", F.forward_origin)
async def forwarded(m: Message, bot: Bot):
    if isinstance(m.forward_origin, MessageOriginChannel):
        if await need_premium(m):
            await m.answer(await try_link(bot, m.from_user.id, m.forward_origin.chat.id))


@user.message(Command("linkgroup"), F.chat.type.in_({"group", "supergroup"}))
async def linkgroup(m: Message, bot: Bot):
    await db.upsert_user(m.from_user.id, m.from_user.username)
    u = await db.get_user(m.from_user.id)
    if u["banned"] or not db.is_premium(u):
        return await m.reply("🔒 You need an active premium plan.")
    await m.reply(await try_link(bot, m.from_user.id, m.chat.id))


@user.message(Command("unlink"))
async def unlink(m: Message, command: CommandObject):
    if command.args and re.fullmatch(r"-?\d+", command.args.strip()):
        await db.x(
            "DELETE FROM chats WHERE chat_id=? AND owner_id=?",
            (int(command.args.strip()), m.from_user.id),
        )
        return await m.answer("✅ Unlinked.")
    rows = await db.q("SELECT * FROM chats WHERE owner_id=?", (m.from_user.id,))
    txt = "\n".join(f"<code>{r['chat_id']}</code> : {html.escape(r['title'])}" for r in rows)
    await m.answer((txt or "No linked chats.") + "\n\nRemove one: <code>/unlink CHAT_ID</code>")


# =====================================================================
#                               ADMIN
# =====================================================================
HELP = """<b>Admin commands</b>

<b>Keys</b>
/genkey 7d 5 label : make keys (1h 1d 7d 30d 365d life)
/keys : list keys
/revokekey ID | /delkey ID

<b>Users</b>
/user ID | /ban ID | /unban ID | /deluser ID
/give ID 30d | /take ID

<b>Shows</b>
/addshow Name | OTT | language | page_url or - | youtube_channel_id or - | keywords
(one show per line works for adding many)
/shows | /pauseshow ID | /resumeshow ID | /delshow ID | /checknow ID

<b>Tools</b>
/broadcast text
/probe URL : see what an OTT page exposes
/testpost [episode|spoiler|promo|trailer] [image_url]
/health | /admin"""


async def dashboard_text():
    s = await db.stats()
    return (
        f"📊 <b>Vault {VERSION} Dashboard</b>\n\n"
        f"👥 Users: {s['users']}   💎 Premium: {s['premium']}   🚫 Banned: {s['banned']}\n"
        f"📢 Linked chats: {s['chats']}\n"
        f"📺 Active shows: {s['shows']}\n"
        f"🔑 Unused keys: {s['keys_free']}\n"
        f"📨 Items announced (24h): {s['sent']}"
    )


def health_text():
    if not scheduler.health:
        return "🩺 No checks yet."
    lines = []
    for k, h in sorted(scheduler.health.items()):
        ago = f"{int(time.time() - h['ok'])}s ago" if h["ok"] else "never"
        icon = "🟢" if h["fails"] == 0 else "🔴"
        line = f"{icon} <b>{html.escape(k)}</b> : last OK {ago}"
        if h["fails"]:
            line += f", {h['fails']} fails: <code>{html.escape(h['err'])}</code>"
        lines.append(line)
    return "🩺 <b>Source health</b>\n" + "\n".join(lines)


async def keys_text():
    out = []
    for k in await db.list_keys():
        if k["revoked"]:
            st = "🚫 revoked"
        elif k["used_by"]:
            st = f"✅ used by <code>{k['used_by']}</code>"
        else:
            st = "🆕 unused"
        out.append(f"#{k['id']} ...{k['hint']} | {dur_label(k['duration'])} | {st} {html.escape(k['label'] or '')}")
    return "🔑 <b>Latest keys</b>\n" + ("\n".join(out) or "none")


async def shows_text():
    out = []
    for s in await db.q("SELECT * FROM shows ORDER BY id"):
        mark = "🟢" if s["active"] else "⏸"
        src = (" | web" if s["page_url"] else "") + (" | yt" if s["yt_channel"] else "")
        out.append(f"{mark} #{s['id']} {html.escape(s['name'])} | {s['ott']} | {s['language']}{src}")
    return "📺 <b>Shows</b>\n" + ("\n".join(out) or "none. Use /addshow")


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🔄 Refresh", "adm:dash"), btn("🩺 Health", "adm:health")],
        [btn("🔑 Keys", "adm:keys"), btn("📺 Shows", "adm:shows")],
        [btn("📖 Commands", "adm:help")],
    ])


@admin.message(Command("admin"))
async def admin_panel(m: Message):
    await m.answer(await dashboard_text(), reply_markup=admin_kb())


@admin.callback_query(F.data.startswith("adm:"))
async def admin_cb(cb: CallbackQuery):
    which = cb.data.split(":")[1]
    if which == "dash":
        text = await dashboard_text()
    elif which == "keys":
        text = await keys_text()
    elif which == "shows":
        text = await shows_text()
    elif which == "health":
        text = health_text()
    else:
        text = HELP
    try:
        await cb.message.edit_text(cut(text), reply_markup=admin_kb())
    except Exception:
        pass
    await cb.answer()


@admin.message(Command("help"))
async def admin_help(m: Message):
    await m.answer(HELP)


@admin.message(Command("health"))
async def health_cmd(m: Message):
    await m.answer(health_text())


@admin.message(Command("keys"))
async def keys_cmd(m: Message):
    await m.answer(cut(await keys_text()))


@admin.message(Command("genkey"))
async def genkey(m: Message, command: CommandObject):
    a = (command.args or "").split(maxsplit=2)
    dur = parse_duration(a[0]) if a else None
    if dur is None:
        return await m.answer(
            "Usage: <code>/genkey 7d 5 optional-label</code>\n"
            "Durations: 1h 1d 7d 30d 365d life"
        )
    n = 1
    if len(a) > 1 and a[1].isdigit():
        n = min(max(int(a[1]), 1), 50)
    label = a[2] if len(a) > 2 else ""
    keys = await db.create_keys(dur, n, label)
    await m.answer(
        f"🔑 <b>{n} key(s), {dur_label(dur)}</b>\n"
        "(The timer starts when the user redeems it)\n\n"
        + "\n".join(f"<code>{k}</code>" for k in keys)
    )


@admin.message(Command("revokekey"))
async def revokekey(m: Message, command: CommandObject):
    if not (command.args and command.args.strip().isdigit()):
        return await m.answer("Usage: /revokekey ID")
    n = await db.x("UPDATE keys SET revoked=1 WHERE id=?", (int(command.args),))
    await m.answer(
        "✅ Revoked. If it was already redeemed, the user keeps that time. Use /take to remove it."
        if n else "Key not found."
    )


@admin.message(Command("delkey"))
async def delkey(m: Message, command: CommandObject):
    if not (command.args and command.args.strip().isdigit()):
        return await m.answer("Usage: /delkey ID")
    n = await db.x("DELETE FROM keys WHERE id=?", (int(command.args),))
    await m.answer("🗑 Deleted." if n else "Key not found.")


def _uid(command):
    a = (command.args or "").split()
    if a and a[0].lstrip("-").isdigit():
        return int(a[0])
    return None


@admin.message(Command("user"))
async def user_info(m: Message, command: CommandObject):
    uid = _uid(command)
    u = await db.get_user(uid) if uid else None
    if not u:
        return await m.answer("User not found. Usage: /user ID")
    chats = await db.scalar("SELECT COUNT(*) FROM chats WHERE owner_id=?", (uid,))
    await m.answer(
        f"👤 <code>{uid}</code> @{html.escape(u['username'] or '-')}\n"
        f"⏳ {db.remaining(u['premium_until'])}\n"
        f"🚫 banned: {bool(u['banned'])}   📵 blocked bot: {bool(u['blocked'])}\n"
        f"🌐 {u['languages']}\n📺 {u['otts']}\n📢 chats: {chats}"
    )


@admin.message(Command("ban"))
async def ban(m: Message, command: CommandObject):
    uid = _uid(command)
    if uid and await db.x("UPDATE users SET banned=1 WHERE id=?", (uid,)):
        return await m.answer("🚫 Banned.")
    await m.answer("Usage: /ban ID (user must have started the bot)")


@admin.message(Command("unban"))
async def unban(m: Message, command: CommandObject):
    uid = _uid(command)
    if uid and await db.x("UPDATE users SET banned=0 WHERE id=?", (uid,)):
        return await m.answer("✅ Unbanned.")
    await m.answer("Usage: /unban ID")


@admin.message(Command("deluser"))
async def deluser(m: Message, command: CommandObject):
    uid = _uid(command)
    if not uid:
        return await m.answer("Usage: /deluser ID")
    await db.x("DELETE FROM chats WHERE owner_id=?", (uid,))
    await db.x("DELETE FROM users WHERE id=?", (uid,))
    await m.answer("🗑 User deleted.")


@admin.message(Command("give"))
async def give(m: Message, command: CommandObject):
    a = (command.args or "").split()
    uid = _uid(command)
    dur = parse_duration(a[1]) if len(a) == 2 else None
    if uid is None or dur is None or not await db.get_user(uid):
        return await m.answer("Usage: /give ID 30d (the user must have started the bot)")
    until = await db.extend_premium(uid, dur)
    await m.answer(f"💎 Premium now: {db.remaining(until)}")


@admin.message(Command("take"))
async def take(m: Message, command: CommandObject):
    uid = _uid(command)
    if uid and await db.x("UPDATE users SET premium_until=0 WHERE id=?", (uid,)):
        return await m.answer("✅ Premium removed.")
    await m.answer("Usage: /take ID")


# ---------------- shows ----------------
def _part(p, i):
    if len(p) > i and p[i] != "-":
        return p[i]
    return ""


@admin.message(Command("addshow"))
async def addshow(m: Message, command: CommandObject):
    added, errs = [], []
    for line in (command.args or "").splitlines():
        if not line.strip():
            continue
        p = [x.strip() for x in line.split("|")]
        if len(p) < 3:
            errs.append(f"❌ {html.escape(line[:40])} : need Name | OTT | language")
            continue
        ott = next((o for o in OTTS if o.lower() == p[1].lower()), None)
        lang = p[2].lower()
        if not ott or lang not in LANGS:
            errs.append(
                f"❌ {html.escape(p[0])} : OTT must be one of {', '.join(OTTS)}; "
                f"language one of {', '.join(LANGS)}"
            )
            continue
        ok = await db.add_show(p[0], ott, lang, _part(p, 3), _part(p, 4), _part(p, 5))
        if ok:
            added.append(p[0])
        else:
            errs.append(f"⚠️ {html.escape(p[0])} already exists on {ott}")
    if not added and not errs:
        return await m.answer(
            "Usage:\n/addshow Name | OTT | language | page_url or - | youtube_channel_id or - | keywords"
        )
    text = ""
    if added:
        text += f"✅ Added: {html.escape(', '.join(added))}\n"
    text += "\n".join(errs)
    await m.answer(cut(text))


@admin.message(Command("shows"))
async def shows_cmd(m: Message):
    await m.answer(cut(await shows_text()))


@admin.message(Command("pauseshow", "resumeshow", "delshow"))
async def show_ctl(m: Message, command: CommandObject):
    a = command.args
    if not (a and a.strip().isdigit()):
        return await m.answer("Usage: /pauseshow ID | /resumeshow ID | /delshow ID")
    sid = int(a)
    if command.command == "delshow":
        await db.x("DELETE FROM shows WHERE id=?", (sid,))
    elif command.command == "resumeshow":
        await db.x("UPDATE shows SET active=1 WHERE id=?", (sid,))
    else:
        await db.x("UPDATE shows SET active=0 WHERE id=?", (sid,))
    await m.answer("✅ Done.")


@admin.message(Command("checknow"))
async def checknow(m: Message, command: CommandObject):
    a = command.args
    show = None
    if a and a.strip().isdigit():
        show = await db.q("SELECT * FROM shows WHERE id=?", (int(a),), one=True)
    if not show:
        return await m.answer("Usage: /checknow ID")
    ok = await scheduler.check_show(show)
    await m.answer("✅ Checked." if ok else "⚠️ Source failed. See /health")


# ---------------- tools ----------------
@admin.message(Command("broadcast"))
async def broadcast(m: Message, command: CommandObject):
    if not command.args:
        return await m.answer("Usage: /broadcast your text (HTML allowed)")
    ids = [r["id"] for r in await db.q("SELECT id FROM users WHERE banned=0 AND blocked=0")]
    text = command.args

    async def go():
        ok = 0
        for i in ids:
            try:
                await sender.tg(
                    "sendMessage",
                    {"chat_id": str(i), "text": text, "parse_mode": "HTML"},
                )
                ok += 1
            except Exception:
                pass
        await sender.notify_admins(f"📢 Broadcast finished: {ok} of {len(ids)} delivered.")

    scheduler.spawn(go())
    await m.answer(f"📢 Sending to {len(ids)} users...")


@admin.message(Command("probe"))
async def probe(m: Message, command: CommandObject):
    url = (command.args or "").strip()
    if not url.startswith("http"):
        return await m.answer("Usage: /probe https://...")
    try:
        r = await sources.web.get(url)
    except Exception as e:
        return await m.answer(f"❌ {html.escape(str(e))[:500]}")
    t = r.text
    types = sorted(set(re.findall(r'"@type"\s*:\s*"(\w+)"', t)))
    og = re.findall(r'<meta[^>]+property="og:(title|image)"[^>]+content="([^"]+)"', t)
    try:
        items = await sources.fetch_page({"page_url": url})
    except Exception:
        items = []
    lines = [
        f"HTTP {r.status_code} | {r.headers.get('content-type', '')[:40]} | {len(t)} bytes",
        f"JSON-LD types: {types or 'none'}",
        f"__NEXT_DATA__ present: {'__NEXT_DATA__' in t}",
        f"og tags: {html.escape(str(og[:2]))[:300]}",
        f"Parsed items: {len(items)}",
    ]
    for it in items[:5]:
        lines.append(
            f"- {it.ctype} | ep {it.episode_number} | "
            f"{html.escape(it.title)[:60]} | {it.release_dt:%d %b %H:%M}"
        )
    await m.answer(cut("\n".join(lines)))


@admin.message(Command("testpost"))
async def testpost(m: Message, command: CommandObject):
    a = (command.args or "").split()
    ctype = a[0] if a and a[0] in postformat.HEAD else "episode"
    imgs = [x for x in a if x.startswith("http")]
    show = {"name": "Bigg Boss", "ott": "JioHotstar", "language": "bengali"}
    item = sources.Item(
        ctype,
        "test",
        "BBBan Day 85: Top 8 Face the Press",
        "https://www.hotstar.com/in/shows/bigg-boss/1271682428/bbban-day-85-top-8-face-the-press/1271699357",
        datetime.now(sources.IST),
        "86",
        "1",
        imgs,
    )
    caption, markup = postformat.build(item, show)
    img = await sender.fetch_image(imgs) if imgs else None
    if imgs and img is None:
        await m.answer("⚠️ That image was rejected (too small, not 16:9, or not readable). Sending text only.")
    await sender.fan_out([m.from_user.id], caption, markup, img)


# =====================================================================
#                               START
# =====================================================================
async def main():
    await db.init()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(addshow.router)
	dp.include_router(admin)
    dp.include_router(user)
    await bot.delete_webhook(drop_pending_updates=True)
    scheduler.spawn(scheduler.run())
    scheduler.spawn(scheduler.expiry_loop())
    logging.info("Vault bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
