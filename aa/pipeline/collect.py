"""Этап 1: сбор вакансий из включённых источников и источников по стране."""
from __future__ import annotations

import logging
from aa.core import db, redact
from aa.vacancies import upsert_vacancy
from aa.collectors import registry
from aa.collectors import by_country

log = logging.getLogger("aa.pipeline.collect")


def collect(cfg: dict, sources: list[str], stats: dict, errors: list[str], hh_tool) -> None:
    """Сбор по реестру источников (aa/collectors/registry.py)."""
    con = db()
    b = dict(cfg["boards"])
    for src in by_country.auto(cfg, con):   # источники по стране пользователя, если не выключены явно
        b.setdefault(src, True)
    ctx = registry.Ctx(cfg=cfg, days=cfg["limits"]["lookback_days"], b=b, hh_tool=hh_tool)
    for name in sources:
        s = registry.get(name)
        if not s or not s.collect or not registry.enabled(s, ctx):
            continue   # выключенные источники не попадают в отчёт
        if name == "hh" and hh_tool is None:
            errors.append("hh: нет авторизации — войдите заново: /setup → «Войти в hh»")
            continue
        fetched = new = 0
        try:
            for v in s.collect(ctx):
                fetched += 1
                if upsert_vacancy(con, v):
                    new += 1
                if fetched % 20 == 0:   # короткие транзакции: сбор идёт минутами, а watch и бот пишут в ту же базу
                    con.commit()
            con.commit()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}: {redact(str(e))[:200]}")
            log.exception("collect %s", name)
        stats.setdefault("fetched", {})[name] = fetched
        stats.setdefault("new", {})[name] = new
        if fetched == 0 and registry.has_key(s) and not s.filters_inside:   # без ключа или всё отсеяно фильтром ролей: не поломка
            errors.append(f"{name}: 0 вакансий — возможно, источник сломался")
