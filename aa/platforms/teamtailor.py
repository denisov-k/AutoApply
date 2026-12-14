"""Teamtailor (*.teamtailor.com)."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from aa.texttools import strip_html
NAME = "teamtailor"
HOSTS = r"teamtailor\.com"
FEED = "https://{}.teamtailor.com/jobs.rss"


def _rfc822(s: str) -> str:
    try:
        return parsedate_to_datetime(s).isoformat()
    except (TypeError, ValueError):
        return ""


def feed(c, slug: str) -> tuple[str, list[dict]]:
    r = c.get(FEED.format(slug))
    r.raise_for_status()
    root = ET.fromstring(r.content)
    ch = root.find("channel")
    name, out = slug, []
    for it in ch.findall("item") if ch is not None else []:
        vals = {c2.tag.split("}")[-1]: (c2.text or "").strip() for c2 in it}
        name = vals.get("company_name") or name
        locs = [" ".join((x.text or "").strip() for x in loc.iter() if x is not loc and (x.text or "").strip())
                for loc in it.iter() if loc.tag.split("}")[-1] == "location"]
        out.append({"id": vals.get("guid") or vals.get("link"), "title": vals.get("title") or "",
                    "location": "; ".join(x for x in locs if x),
                    "remote": vals.get("remoteStatus") in ("fully", "temporary"),
                    "url": vals.get("link") or "", "apply_url": vals.get("link") or "",
                    "posted": _rfc822(vals.get("pubDate") or ""),
                    "description": strip_html(vals.get("description") or ""), "salary": None})
    return name, out
