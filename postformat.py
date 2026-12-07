import html
import unicodedata
from datetime import timedelta, timezone

from config import BRAND, LANGS, VERSION

IST = timezone(timedelta(hours=5, minutes=30))

# First line of the notification, by content type
HEAD = {
    "episode": "First",
    "spoiler": "Spoiler",
    "promo": "Promo",
    "trailer": "Trailer",
}

CAPTION_LIMIT = 1000   # Telegram allows 1024, this keeps a safe gap


def _keep(c):
    """Keep letters, digits, underscore and Bengali/Hindi vowel signs."""
    return c.isalnum() or c == "_" or unicodedata.category(c).startswith("M")


def ott_tag(ott):
    return "".join(c for c in ott if _keep(c))


def show_tag(name):
    words = [w[:1].upper() + w[1:] for w in name.split()]
    tag = "".join(c for c in "".join(words) if _keep(c))
    return tag or "Show"


def _u16(text):
    """Length the way Telegram counts it."""
    return len(text.encode("utf-16-le")) // 2


def _caption(item, show, title):
    e = html.escape
    d = item.release_dt.astimezone(IST)
    lang = LANGS.get(show["language"], show["language"].title())
    head = HEAD.get(item.ctype, "First")
    return (
        f"⚡️#{head}_On_{ott_tag(show['ott'])}\n"
        f"🤩#{BRAND} #{VERSION} #{show_tag(show['name'])}\n"
        f"\n"
        f"𝙎𝙚𝙧𝙞𝙖𝙡 𝙉𝙖𝙢𝙚: {e(show['name'])}\n"
        f"𝙀𝙥𝙞𝙨𝙤𝙙𝙚 𝙉𝙖𝙢𝙚: {e(title)}\n"
        f"𝙀𝙥𝙞𝙨𝙤𝙙𝙚 𝙉𝙪𝙢𝙗𝙚𝙧: {e(item.episode_number or 'N/A')}\n"
        f"𝙎𝙚𝙖𝙨𝙤𝙣 𝙉𝙪𝙢𝙗𝙚𝙧: {e(item.season_number or '1')}\n"
        f"𝙇𝙖𝙣𝙜𝙪𝙖𝙜𝙚: {e(lang)}\n"
        f"𝙁𝙧𝙤𝙢 𝙊𝙏𝙏: {e(show['ott'])}\n"
        f"𝙍𝙚𝙡𝙚𝙖𝙨𝙚 𝘿𝙖𝙮: {d.strftime('%A')}\n"
        f"𝙍𝙚𝙡𝙚𝙖𝙨𝙚 𝘿𝙖𝙩𝙚: {d.day} {d.strftime('%b')}, {d.year}\n"
        f"\n"
        f"𝙇𝙞𝙣𝙠: <code>{e(item.url)}</code>\n"
        f"\n"
        f"Thanks For Using {BRAND} Notifier Bot 💚"
    )


def build(item, show):
    """Returns (caption_html, reply_markup_dict)."""
    title = " ".join(item.title.split())
    caption = _caption(item, show, title)
    while _u16(caption) > CAPTION_LIMIT and len(title) > 20:
        title = title[: max(20, len(title) - 20)].rstrip() + "..."
        caption = _caption(item, show, title)

    label = show["name"] if len(show["name"]) <= 40 else show["name"][:37] + "..."
    markup = {
        "inline_keyboard": [
            [{"text": f"📥 {label}", "url": item.url, "style": "success"}]
        ]
    }
    return caption, markup
