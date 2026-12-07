import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from config import PROXY_URL

IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/124 Mobile Safari/537.36",
    "Accept-Language": "en-IN,en;q=0.9,bn;q=0.8,hi;q=0.7",
}
web = httpx.AsyncClient(headers=HEADERS, timeout=20, follow_redirects=True, proxy=PROXY_URL)

_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


@dataclass
class Item:
    ctype: str                  # episode | spoiler | promo | trailer
    item_id: str
    title: str
    url: str
    release_dt: datetime
    episode_number: str = None
    season_number: str = None
    thumbs: list = field(default_factory=list)   # best quality first


def parse_dt(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=IST)
    return d


def classify(title):
    """Decides if a title is a trailer, spoiler or promo. Returns None if it is none of them."""
    t = title.lower()
    if "trailer" in t or "teaser" in t or "ট্রেলার" in t or "টিজার" in t:
        return "trailer"
    if "spoiler" in t or "sneak peek" in t or "স্পয়লার" in t:
        return "spoiler"
    if "promo" in t or "preview" in t or "upcoming" in t or "প্রোমো" in t:
        return "promo"
    return None


def ep_from_title(title):
    t = title.translate(_DIGITS)
    m = re.search(r"(?:episode|ep\.?|পর্ব)\s*#?\s*(\d+)", t, re.I)
    return m.group(1) if m else None


# ---------------- YouTube (official channels, free RSS) ----------------
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
_yt_cache = {}


async def _yt_entries(channel_id):
    hit = _yt_cache.get(channel_id)
    if hit and time.time() - hit[0] < 25:
        return hit[1]
    r = await web.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}")
    r.raise_for_status()
    out = []
    for e in ET.fromstring(r.content).findall("a:entry", NS):
        out.append((
            e.findtext("yt:videoId", namespaces=NS),
            e.findtext("a:title", namespaces=NS) or "",
            parse_dt(e.findtext("a:published", namespaces=NS)),
        ))
    _yt_cache[channel_id] = (time.time(), out)
    return out


def yt_thumbs(vid):
    """Only real 16:9 images. The 4:3 ones (sddefault, hqdefault) have black bars, so they are not used."""
    return [
        f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
        f"https://i.ytimg.com/vi/{vid}/hq720.jpg",
        f"https://i.ytimg.com/vi_webp/{vid}/maxresdefault.webp",
        f"https://i.ytimg.com/vi_webp/{vid}/hq720.webp",
    ]


async def fetch_youtube(show):
    kws = [k.strip().lower() for k in (show["keywords"] or show["name"]).split(",") if k.strip()]
    items = []
    for vid, title, dt in await _yt_entries(show["yt_channel"]):
        ctype = classify(title)
        if not ctype or not dt or not vid:
            continue
        if not any(k in title.lower() for k in kws):
            continue
        items.append(Item(
            ctype, "yt:" + vid, title, f"https://www.youtube.com/watch?v={vid}",
            dt, ep_from_title(title), None, yt_thumbs(vid),
        ))
    return items


# ---------------- OTT page reader (JSON-LD data on the page) ----------------
def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _imgs(v):
    if isinstance(v, str):
        return [v] if v.startswith("http") else []
    if isinstance(v, list):
        return [u for x in v for u in _imgs(x)]
    if isinstance(v, dict):
        return _imgs(v.get("url") or v.get("contentUrl") or "")
    return []


def _variants(url):
    """If the link asks for a small width, also try a 1280 wide version first."""
    try:
        p = urlparse(url)
        qs = dict(parse_qsl(p.query))
        changed = False
        for k in ("w", "width"):
            if k in qs and qs[k].isdigit() and int(qs[k]) < 1280:
                qs[k] = "1280"
                changed = True
        if not changed:
            return [url]
        for k in ("h", "height"):
            qs.pop(k, None)
        bigger = urlunparse(p._replace(query=urlencode(qs)))
        return [bigger, url]
    except Exception:
        return [url]


def _clean_thumbs(raw):
    out = []
    for u in raw:
        for v in _variants(u):
            if v not in out:
                out.append(v)
    return out


async def fetch_page(show):
    r = await web.get(show["page_url"])
    r.raise_for_status()
    items, seen = [], set()
    blocks = re.findall(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", r.text, re.S | re.I)
    for block in blocks:
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for n in _walk(data):
            t = n.get("@type")
            types = set(t if isinstance(t, list) else [t])
            if not types & {"TVEpisode", "Episode", "VideoObject", "Clip"}:
                continue
            title = n.get("name") or ""
            url = n.get("url") or n.get("@id") or show["page_url"]
            dt = parse_dt(n.get("uploadDate") or n.get("datePublished") or n.get("dateCreated"))
            ctype = "episode" if types & {"TVEpisode", "Episode"} else classify(title)
            if not (title and dt and ctype) or url in seen:
                continue
            seen.add(url)
            season = n.get("partOfSeason")
            season_no = None
            if isinstance(season, dict) and season.get("seasonNumber"):
                season_no = str(season["seasonNumber"])
            ep_no = str(n["episodeNumber"]) if n.get("episodeNumber") else ep_from_title(title)
            raw = _imgs(n.get("thumbnailUrl")) + _imgs(n.get("image"))
            items.append(Item(ctype, url, title, url, dt, ep_no, season_no, _clean_thumbs(raw)))
    return items
