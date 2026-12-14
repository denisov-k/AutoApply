"""CryptoJobsList: RSS."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterator

import feedparser
from bs4 import BeautifulSoup

from aa.core import Vacancy

from aa.texttools import strip_html
from aa.texttools import is_recent
from aa.web import http_client
def cryptojobslist(days: int) -> Iterator[Vacancy]:
    with http_client() as c:
        r = c.get("https://cryptojobslist.com/rss")
        r.raise_for_status()
    feed = feedparser.parse(r.text)
    for e in feed.entries:
        ts = None
        if e.get("published_parsed"):
            ts = datetime(*e.published_parsed[:6], tzinfo=timezone.utc).isoformat()
        if not is_recent(ts, days):
            continue
        title = e.get("title", "")
        company = e.get("author", "")
        m = re.search(r"-at-([a-z0-9-]+)$", e.get("link", ""))
        if not company and m:
            company = m.group(1).replace("-", " ").title()
        loc = e.get("media_location") or ""
        yield Vacancy(
            id=f"cjl:{e.get('id') or e.get('link')}", source="cryptojobslist", url=e.get("link", ""), title=title,
            company=company, location=str(loc)[:120], remote=bool(re.search(r"remote", f"{loc} {e.get('link', '')}", re.I)),
            description=strip_html(e.get("summary"))[:3000], posted_at=ts or "", extra={"needs_details": True},
        )


def cryptojobslist_details(v: Vacancy) -> Vacancy:
    with http_client() as c:
        r = c.get(v.url)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            body = soup.select_one("[class*=jobDescription]") or soup.select_one("article") or soup.select_one("main")
            if body:
                v.description = body.get_text("\n", strip=True)[:6000] + "\n" + v.description[:500]
    v.extra.pop("needs_details", None)
    return v
