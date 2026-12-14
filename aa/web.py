"""Сеть: HTTP-клиент с честным User-Agent, чистка ссылок, текст страницы, площадки с откликом внутри (Indeed, LinkedIn...)."""
from __future__ import annotations
import html
import json
import re
from urllib.parse import urlparse
import httpx
from bs4 import BeautifulSoup
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"


def http_client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9,ru;q=0.8"}, timeout=30, follow_redirects=True)


def clean_url(u: str) -> str:
    """Убирает utm-метки: по ним удобнее сравнивать и не тащим трекинг в формы."""
    u = html.unescape(u or "").strip()
    if "?" not in u:
        return u
    base, _, q = u.partition("?")
    keep = [kv for kv in q.split("&") if kv and not kv.lower().startswith(("utm_", "ref=", "fbclid", "gclid"))]
    return base + ("?" + "&".join(keep) if keep else "")


def page_text(url: str, limit: int = 6000) -> tuple[str, str]:
    """Текст страницы вакансии по ссылке (после редиректов) и её конечный адрес."""
    with http_client() as c:
        r = c.get(url, follow_redirects=True)
    if r.status_code != 200:
        return "", url
    soup = BeautifulSoup(r.text, "html.parser")
    for s in soup.find_all("script", type="application/ld+json"):  # JobPosting: самое чистое описание
        try:
            data = json.loads(s.string or "")
        except ValueError:
            continue
        for d in (data if isinstance(data, list) else [data]):
            if isinstance(d, dict) and d.get("@type") == "JobPosting" and d.get("description"):
                org = (d.get("hiringOrganization") or {}).get("name", "") if isinstance(d.get("hiringOrganization"), dict) else ""
                desc = BeautifulSoup(html.unescape(d["description"]), "html.parser").get_text("\n", strip=True)
                return f"{d.get('title', '')}\n{org}\n{desc}"[:limit], clean_url(str(r.url))
    for tag in soup(["script", "style", "nav", "header", "footer", "noscript", "svg", "form"]):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    return main.get_text("\n", strip=True)[:limit], clean_url(str(r.url))


# Площадки, где отклик идёт внутри самой площадки. Их правила запрещают автоматизировать отклик (у Indeed прямо),
# поэтому такие вакансии бот не заполняет: готовит письмо и ответы, отправляет владелец (aa/apply/webforms.py).
# Агрегаторы с переходом (Adzuna и т.п.) сюда не входят: отклик у них на сайте работодателя.
PLATFORM_RE = re.compile(r"(^|\.)(indeed\.[a-z.]+|linkedin\.com|stepstone\.[a-z.]+|glassdoor\.[a-z.]+|"
                         r"totaljobs\.com|monster\.[a-z.]+|reed\.co\.uk|xing\.com|superjob\.ru|trudvsem\.ru)$", re.I)


def platform_of(url: str | None) -> str | None:
    host = (urlparse(url or "").hostname or "").lower()
    return host if host and PLATFORM_RE.search(host) else None
