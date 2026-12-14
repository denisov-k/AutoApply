"""Общее для сборщиков: HTTP-клиент, свежесть, деньги из текста, текст страницы по ссылке, площадки с откликом внутри, переход по ссылке (Adzuna, рассылки)."""
from __future__ import annotations

import logging


from aa.core import Vacancy
from aa.web import page_text, platform_of


log = logging.getLogger("aa.collectors")


def click_details(v: Vacancy) -> Vacancy:
    """Вакансия по ссылке-переходу (Adzuna, письмо-рассылка): куда ведёт ссылка и полный текст, если страница
    его отдаёт. Отклик внутри площадки (Indeed и т.п.) помечается: его отправляет владелец."""
    v.extra.pop("needs_details", None)
    try:
        text, final = page_text(v.extra.get("apply_url") or v.url)
    except Exception as e:  # noqa: BLE001
        log.warning("текст вакансии %s не прочитался: %s", v.url, e)
        text, final = "", ""
    if final:
        v.extra["apply_url"] = final
    plat = platform_of(final or v.extra.get("apply_url") or v.url)
    if plat:
        v.extra["platform_apply"] = plat
    if len(text) >= 200:
        v.description = f"{v.description}\n\n{text}"[:6000]
    elif len(v.description) < 300:
        v.extra["thin"] = True
    return v
