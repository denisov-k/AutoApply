"""Workable (apply.workable.com)."""
from __future__ import annotations

from aa.texttools import strip_html
NAME = "workable"
HOSTS = r"workable\.com"
FEED = "https://apply.workable.com/api/v1/widget/accounts/{}?details=true"


def feed(c, slug: str) -> tuple[str, list[dict]]:
    r = c.get(FEED.format(slug))
    r.raise_for_status()
    d = r.json()
    out = []
    for j in d.get("jobs") or []:
        out.append({"id": j.get("shortcode"), "title": j.get("title") or "",
                    "location": ", ".join(x for x in (j.get("city"), j.get("country")) if x),
                    "remote": bool(j.get("telecommuting")), "url": j.get("url") or "",
                    "apply_url": j.get("application_url") or j.get("url") or "",
                    "posted": j.get("published_on") or j.get("created_at") or "",
                    "description": strip_html(j.get("description") or ""), "salary": None})
    return d.get("name") or slug, out
