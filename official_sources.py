"""Adapt the RCB bulletin index and URE's historical RSS archive for collection."""
from datetime import datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup

from config import RCB_BULLETINS, URE_FEED
from http_util import request_timeout


def rcb_entries(page, now):
    # The index has calendar dates only. Never assign a new time to an old alert.
    today = now.astimezone(ZoneInfo("Europe/Warsaw")).strftime("%d.%m.%Y")
    soup = BeautifulSoup(page, "html.parser")
    for link in soup.select('.title a[href^="/web/rcb/alert-rcb-"]'):
        card = link.parent.parent
        date = card.select_one(".event .date")
        if not date or date.get_text(strip=True) != today:
            continue
        title = link.get_text(" ", strip=True)
        intro = card.select_one(".intro")
        summary = intro.get_text(" ", strip=True) if intro else ""
        if any(word in (title + " " + summary).lower() for word in ("trening", "ćwiczenia")):
            continue
        yield {"title": title, "summary": summary, "link": urljoin(RCB_BULLETINS, link["href"]),
               "date_only": today}


def read_feed(url, now):
    if url == RCB_BULLETINS:
        response = requests.get(url, timeout=request_timeout())
        response.raise_for_status()
        return "RCB", rcb_entries(response.content, now)
    if url == URE_FEED:
        # The newest entries come first, followed by thousands of archived notices.
        data = bytearray()
        with requests.get(url, timeout=request_timeout(), stream=True) as response:
            response.raise_for_status()
            for block in response.iter_content(16384):
                data.extend(block)
                if data.count(b"</item>") >= 50:
                    del data[data.rindex(b"</item>") + len(b"</item>"):]
                    data.extend(b"</channel></rss>")
                    break
        feed = feedparser.parse(bytes(data))
    else:
        feed = feedparser.parse(url)
    return feed.feed.get("title", url), feed.entries
