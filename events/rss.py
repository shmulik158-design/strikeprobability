"""Google News search RSS -> articles table. Added 31 Dec 2026, when GDELT refused every request for days.

The feed returns at most 100 headlines per query, so each run asks for the last few hours only and the query is
split in two. Same rules as GDELT: headline, outlet and time only; duplicates are dropped before any model call.
"""
import xml.etree.ElementTree as ET
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime

from collectors.common import get
from db import now_iso, parse_iso, to_iso, write_obs
from events.fetch import store_articles

SOURCE = "news_rss"
API = "https://news.google.com/rss/search"
QUERIES = ["Iran (strike OR attack OR missile OR drone OR airstrike)",
           "Iran (military OR ceasefire OR evacuation OR IRGC OR CENTCOM)"]
MAX_ITEMS = 100


def parse_feed(xml: str, fetched: str) -> list[tuple]:
    out = []
    for it in ET.fromstring(xml).iter("item"):
        title, outlet = (it.findtext("title") or "").strip(), (it.findtext("source") or "").strip()
        if outlet and title.endswith(" - " + outlet):
            title = title[:-len(outlet) - 3].strip()
        pub = it.findtext("pubDate")
        when = to_iso(parsedate_to_datetime(pub).astimezone(timezone.utc)) if pub else fetched
        out.append((it.findtext("link"), title, outlet, when))
    return out


def collect(con):
    fetched = now_iso()
    last = con.execute("SELECT MAX(observed_at) FROM observations WHERE source=? AND ok=1", (SOURCE,)).fetchone()[0]
    gap = parse_iso(fetched) - parse_iso(last) if last else timedelta(days=1)
    hours = min(max(int(gap.total_seconds() // 3600) + 2, 3), 24)
    items, capped = [], 0
    for q in QUERIES:
        got = parse_feed(get(API, {"q": f"{q} when:{hours}h", "hl": "en-US", "gl": "US", "ceid": "US:en"},
                             as_json=False), fetched)
        capped += len(got) >= MAX_ITEMS
        items += got
    if not items:
        raise RuntimeError("the feed returned no headlines")   # never read as "no news"
    c = store_articles(con, items, fetched)
    write_obs(con, SOURCE, float(c["new"]), {"returned": len(items), **c, "hours": hours, "capped_queries": capped},
              ok=True, observed_at=fetched, fetched_at=fetched)
