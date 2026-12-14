"""getmatch: открытый API, только IT, с вилками."""
from __future__ import annotations

import html
import re
import time
from typing import Iterator


from aa.core import Vacancy


from aa.texttools import strip_html
from aa.collectors.common import log
from aa.texttools import is_recent
from aa.web import http_client
def getmatch(days: int) -> Iterator[Vacancy]:
    with http_client() as c:
        for page in range(12):
            r = None
            for attempt in range(3):
                r = c.get("https://getmatch.ru/api/offers", params={"p": 1, "pa": "all", "limit": 100, "offset": page * 100})
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                    break
                time.sleep(10 * (attempt + 1))
            else:
                log.warning("getmatch offset %s: HTTP %s", page * 100, r.status_code if r else "?")
                return
            offers = r.json().get("offers") or []
            if not offers:
                return
            for o in offers:
                if not o.get("is_active", True) or not is_recent(o.get("published_at"), days):
                    continue
                loc = ", ".join(str(x.get("name") or x) if isinstance(x, dict) else str(x)
                                for x in (o.get("location_items") or []))
                req = str(o.get("location_requirements") or "")
                remote = bool(re.search(r"remote|удал", f"{loc} {req}", re.I))
                skills = ", ".join((s.get("name") or "") for s in (o.get("skills_objects") or []) if isinstance(s, dict))
                taxes = o.get("salary_taxes")
                desc = strip_html(o.get("description_html") or o.get("offer_description") or "")
                if skills:
                    desc += f"\nНавыки: {skills}"
                if o.get("salary_description"):
                    desc += f"\nЗарплата: {o['salary_description']}"
                if taxes:
                    desc += f"\nВилка указана {'на руки' if taxes == 'net' else 'до вычета налогов'}"
                yield Vacancy(
                    id=f"getmatch:{o['id']}", source="getmatch", url="https://getmatch.ru" + (o.get("url") or f"/vacancies/{o['id']}"),
                    title=html.unescape(o.get("position") or ""), company=(o.get("company") or {}).get("name", ""),
                    salary_from=o.get("salary_display_from"), salary_to=o.get("salary_display_to"),
                    currency=o.get("salary_currency") or ("RUB" if o.get("salary_display_from") else None), salary_period="month",
                    location=(loc + (f" ({req})" if req else ""))[:200], remote=remote,
                    description=desc[:6000], posted_at=o.get("published_at") or "",
                )
            time.sleep(3)
