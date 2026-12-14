"""Хабр Карьера."""
from __future__ import annotations

import time
from typing import Iterator

from bs4 import BeautifulSoup

from aa.core import Vacancy
from aa.collectors.common import log
from aa.texttools import is_recent
from aa.web import http_client
def habr(queries: list[str], days: int) -> Iterator[Vacancy]:
    with http_client() as c:
        for q in queries:
            r = c.get("https://career.habr.com/api/frontend/vacancies",
                      params={"q": q, "remote": "true", "sort": "date", "type": "all", "page": 1})
            if r.status_code != 200:
                log.warning("habr %r: HTTP %s", q, r.status_code)
                continue
            for j in r.json().get("list", []):
                ts = (j.get("publishedDate") or {}).get("date")
                if not is_recent(ts, days):
                    continue
                sal = j.get("salary") or {}
                yield Vacancy(
                    id=f"habr:{j['id']}", source="habr", url=f"https://career.habr.com{j.get('href', '')}",
                    title=j.get("title", ""), company=(j.get("company") or {}).get("title", ""),
                    salary_from=sal.get("from"), salary_to=sal.get("to"), currency=(sal.get("currency") or "rur").upper(),
                    location=", ".join(l.get("title", "") for l in j.get("locations") or []), remote=bool(j.get("remoteWork")),
                    description=", ".join(s.get("title", "") for s in j.get("skills") or []), posted_at=ts or "",
                    extra={"needs_details": True},
                )
            time.sleep(1.5)


def habr_details(v: Vacancy) -> Vacancy:
    with http_client() as c:
        r = c.get(v.url)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            body = soup.select_one(".vacancy-description__text") or soup.select_one(".basic-section--appearance-vacancy-description")
            if body:
                v.description = (body.get_text("\n", strip=True)[:6000] + "\nНавыки: " + v.description)
    return v
