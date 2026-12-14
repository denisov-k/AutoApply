"""Hacker News «Ask HN: Who is hiring?» через API Algolia."""
from __future__ import annotations

import html
import re
from typing import Iterator


from aa.core import Vacancy


from aa.texttools import strip_html
from aa.texttools import parse_money, is_recent
from aa.web import http_client
def hn_hiring(days: int) -> Iterator[Vacancy]:
    """Ежемесячная ветка на HN: каждый корневой комментарий = вакансия, первая строка «Компания | Роль | Место | Деньги»."""
    with http_client() as c:
        r = c.get("https://hn.algolia.com/api/v1/search_by_date",
                  params={"tags": "story,author_whoishiring", "query": "who is hiring", "hitsPerPage": 5})
        r.raise_for_status()
        threads = [h for h in r.json().get("hits", []) if "who is hiring" in (h.get("title") or "").lower()]
        for th in threads[:2]:   # текущий месяц и прошлый (в начале месяца ветка ещё пустая)
            if not is_recent(th.get("created_at"), days + 31):
                continue
            item = c.get(f"https://hn.algolia.com/api/v1/items/{th['objectID']}").json()
            for ch in item.get("children") or []:
                text_html = ch.get("text") or ""
                if not text_html or not is_recent(ch.get("created_at"), days):
                    continue
                first = html.unescape(re.split(r"<p>|\n", text_html, 1)[0])
                first = re.sub(r"<[^>]+>", "", first).strip()
                parts = [p.strip() for p in first.split("|")]
                company = parts[0][:80] if len(parts) > 1 else ""
                body = strip_html(html.unescape(text_html))
                remote = bool(re.search(r"\bremote\b", first, re.I))
                money = next((p for p in parts if re.search(r"[$€£]\s?\d", p)), None)
                if money and (";" in money or len(re.findall(r"[$€£]|usd|eur", money, re.I)) > 2):
                    money = None   # несколько вилок для разных стран: пусть разбирается ИИ по тексту
                lo, hi, cur, period = parse_money(money)
                yield Vacancy(
                    id=f"hn:{ch['id']}", source="hn", url=f"https://news.ycombinator.com/item?id={ch['id']}",
                    title=first[:200], company=company, salary_from=lo, salary_to=hi, currency=cur, salary_period=period,
                    location=" | ".join(parts[2:4])[:120] if len(parts) > 2 else "", remote=remote,
                    description=body[:6000], posted_at=ch.get("created_at") or "",
                )
