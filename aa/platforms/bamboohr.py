"""BambooHR (*.bamboohr.com/careers)."""
from __future__ import annotations

from aa.platforms import slug_title

NAME = "bamboohr"
HOSTS = r"bamboohr\.com"
FEED = "https://{}.bamboohr.com/careers/list"
NOTES = """Форма открывается кнопкой «Apply for This Job». Поле «Please leave this field blank» — ловушка для ботов,
его не трогать. Адрес (улица, дом), город, регион и индекс обязательны: из answers.md. Смена страны очищает
«Province»: сначала страна, потом остальные поля. Перед отправкой обычно reCAPTCHA: её проходит владелец."""


def feed(c, slug: str) -> tuple[str, list[dict]]:
    """Список вакансий без текста и даты: только название и место."""
    r = c.get(FEED.format(slug))
    r.raise_for_status()
    out = []
    for j in r.json().get("result") or []:
        if not j.get("id"):
            continue
        loc = j.get("location") or {}
        place = ", ".join(x for x in (loc.get("city"), loc.get("state")) if x) if isinstance(loc, dict) else str(loc)
        url = f"https://{slug}.bamboohr.com/careers/{j['id']}"
        out.append({"id": j["id"], "title": j.get("jobOpeningName") or "", "location": place,
                    "remote": bool(j.get("isRemote")), "url": url, "apply_url": url, "posted": "",
                    "description": "", "salary": None})
    return slug_title(slug), out
