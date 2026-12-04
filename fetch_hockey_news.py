"""Publish public hockey headlines with source-level last-good fallback."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
import html
import json
import re
import sys
from bs4 import BeautifulSoup

OUT = Path("hockey-news.json")
HA = "https://hockeyallsvenskan.se"
SHL_RSS = "https://www.shl.se/api/articles/rss"
# (display name, source URL, league or None, mixed content)
SOURCES = {
    "shl": ("SHL.se", SHL_RSS, "shl", False),
    "ha": ("HockeyAllsvenskan.se", HA + "/pages/nyheter", "allsvenskan", False),
    "expressen": ("Expressen Hockey", "https://feeds.expressen.se/hockey", None, False),
    "aftonbladet": ("Aftonbladet Hockey", "https://rss.aftonbladet.se/rss2/small/pages/sections/sportbladet/hockey/", None, False),
    "svt": ("SVT Sport Ishockey", "https://www.svt.se/sport/ishockey/rss.xml", None, False),
    "hockeysverige": ("Hockeysverige", "https://hockeysverige.se/feed/", None, False),
    "dagens": ("Dagens Hockey", "https://www.dagenshockey.se/feed/", None, False),
    "dn": ("DN Sport", "https://www.dn.se/rss/sport", None, True),
    "svd": ("SvD", "https://www.svd.se/feed/articles.rss", None, True),
    "corren": ("Corren (Linköping)", "https://www.corren.se/rss/sport", None, True),
    "nsd": ("NSD (Luleå)", "https://www.nsd.se/rss/sport", None, True),
    "norran": ("Norran (Skellefteå)", "https://www.norran.se/rss/sport", None, True),
    "unt": ("UNT (Uppsala)", "https://www.unt.se/rss/sport", None, True),
}


def download(url):
    req = Request(url, headers={"User-Agent": "SHL-briefen/1.0 (+https://github.com/timsor68/SHL-briefen)"})
    with urlopen(req, timeout=12) as res:
        body = res.read(4_000_001)
    if len(body) > 4_000_000:
        raise ValueError("Source response exceeds limit")
    return body


def text(value):
    clean = BeautifulSoup(html.unescape(str(value or "")), "html.parser")
    return " ".join(clean.get_text(" ", strip=True).split())


def safe_url(value, origin):
    if not value:
        return ""
    result = urljoin(origin, value.strip())
    p = urlsplit(result)
    return result if p.scheme in ("http", "https") and p.hostname and not p.username and not p.password else ""


def date(value):
    value = str(value or "").strip()
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (ValueError, TypeError):
            return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def article(title, link, published, origin, now, desc="", img="", tags=()):
    title, link, dt = text(title), safe_url(link, origin), date(published)
    if not title or not link or not dt or dt > now + timedelta(hours=12):
        return None
    summary = text(desc)
    return {"title": title[:240], "link": link, "pubDate": dt.isoformat(timespec="seconds"),
            "description": summary[:180] + ("…" if len(summary) > 180 else ""),
            "thumbnail": safe_url(img, origin), "categories": [text(t) for t in tags if t][:16]}


def parse_ha(body, url, now):
    doc = BeautifulSoup(body, "html.parser")
    for a in doc.select('a[href^="/articles/"][href$="/view"]'):
        title = a.find(["h2", "h3"])
        stamp = a.find("time")
        if title and stamp:
            yield article(title.get_text(" ", strip=True), a.get("href"), stamp.get("datetime"),
                          url, now, img=a.find("img").get("src", "") if a.find("img") else "")


def parse_rss(body, url, now):
    root = ET.fromstring(body)
    for it in root.iter():
        if it.tag.rsplit("}", 1)[-1] != "item":
            continue
        pic = ""
        for child in it:
            if child.tag.startswith("{http://search.yahoo.com/mrss/"):
                if child.tag.endswith("thumbnail") or str(child.get("type", "")).startswith("image/") or child.get("medium") == "image":
                    pic = child.get("url", "")
            elif child.tag == "enclosure" and str(child.get("type", "")).startswith("image/"):
                pic = child.get("url", "")
            if pic:
                break
        yield article(it.findtext("title"), it.findtext("link"), it.findtext("pubDate"), url, now,
                      it.findtext("description"), pic, [node.text for node in it.findall("category")])


def parse_shl_bridge(body, url, now):
    data = json.loads(body)
    if data.get("status") != "ok":
        raise ValueError("SHL feed conversion failed")
    for it in data.get("items", []):
        yield article(it.get("title"), it.get("link"), it.get("pubDate"), url, now, it.get("description"),
                      it.get("thumbnail") or "", it.get("categories") or [])


def load_source(key, cfg, now):
    _, url, _, _ = cfg
    if key == "ha":
        items = parse_ha(download(url), url, now)
    elif key == "shl":
        try:
            rows = list(parse_rss(download(url), url, now))
        except (OSError, ValueError, ET.ParseError):
            rows = []
        items = rows if any(rows) else parse_shl_bridge(
            download("https://api.rss2json.com/v1/api.json?rss_url=" + quote(url, safe="")), url, now)
    else:
        items = parse_rss(download(url), url, now)
    rows = sorted((i for i in items if i), key=lambda x: x["pubDate"], reverse=True)
    by_link = {}
    for item in rows:
        by_link.setdefault(item["link"], item)
    if not by_link:
        raise ValueError("No verifiable headlines")
    return list(by_link.values())[:20]


def main():
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    saved = old.get("sources", {})
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec="seconds")

    def get(entry):
        key, cfg = entry
        name, _, league, mixed = cfg
        prior = saved.get(key, {})
        info = {"name": name, "league": league, "mixed": mixed}
        try:
            items = load_source(key, cfg, now)
            if prior.get("items") and items[0]["pubDate"] < prior["items"][0]["pubDate"]:
                raise ValueError("Source returned older headlines than the saved set")
            return key, {**info, "status": "fresh", "updatedAt": timestamp, "items": items}
        except (OSError, ET.ParseError, ValueError, TypeError, KeyError) as e:
            print(f"::warning::{name}: {e}", file=sys.stderr)
            return key, {**info, "status": "saved" if prior.get("items") else "missing",
                         "updatedAt": prior.get("updatedAt"), "items": prior.get("items") or []}

    with ThreadPoolExecutor(max_workers=6) as pool:
        sources = dict(pool.map(get, SOURCES.items()))
    if not any(feed["status"] == "fresh" for feed in sources.values()):
        raise SystemExit("No usable hockey news; published file left unchanged.")
    path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=OUT.parent, delete=False) as temp:
            path = Path(temp.name)
            json.dump({"generatedAt": timestamp, "sources": sources}, temp,
                      ensure_ascii=False, separators=(",", ":"))
        path.replace(OUT)
    finally:
        if path and path.exists():
            path.unlink()
    print("Published:", {k: len(v["items"]) for k,v in sources.items()})


if __name__ == "__main__":
    main()
