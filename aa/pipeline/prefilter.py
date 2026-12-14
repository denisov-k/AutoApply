"""Этап 2: бесплатный предфильтр (работодатели, стоп-слова, вилка), быстрый разбор названий моделью, подгрузка текста вакансий."""
from __future__ import annotations

import json
import logging
from aa.scoring import filters
from aa.core import db, set_status
from aa.i18n import tr
from aa.collectors import registry
from aa.scoring import triage
from aa.vacancies import row_to_vac

log = logging.getLogger("aa.pipeline.prefilter")


def prefilter_and_enrich(cfg: dict, stats: dict, hh_tool) -> None:
    con = db()
    ctx = registry.Ctx(cfg=cfg, days=cfg["limits"]["lookback_days"], b=cfg.get("boards", {}), hh_tool=hh_tool)
    rows = con.execute("SELECT * FROM vacancies WHERE status='new' ORDER BY found_at DESC").fetchall()
    use_triage = triage.enabled(cfg)
    passed, cands = 0, []
    for r in rows:   # бесплатные проверки: работодатели, стоп-слова, вилка (и регулярка, если разбор выключен)
        v = row_to_vac(r)
        ok, reason = filters.prefilter(v, cfg, include=not use_triage)
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        cands.append(v)
    if use_triage and cands:   # названия смотрит модель (aa/scoring/triage.py); не ответила: регулярка title_include
        kept = triage.keep(cands)
        if kept is None:
            kept = {v.id for v in cands if filters.prefilter(v, cfg)[0]}
            stats["triage"] = tr("регулярка (модель не ответила)")
        for v in cands:
            if v.id not in kept:
                set_status(con, v.id, "filtered", "роль не подходит (по названию)")
        stats["triage_kept"] = tr("{p0} из {p1}", p0=len(kept), p1=len(cands))
        cands = [v for v in cands if v.id in kept]
    for v in cands:
        try:
            v = registry.details(v, ctx)   # дочитать вакансию (aa/collectors/registry.py)
            if v.source == "hh":
                if v.extra.get("archived"):
                    set_status(con, v.id, "filtered", "архивная")
                    continue
                if "got_response" in (v.extra.get("relations") or []):
                    set_status(con, v.id, "filtered", "уже откликались")
                    continue
        except Exception as e:  # noqa: BLE001
            log.warning("enrich %s: %s", v.id, e)
        ok, reason = filters.prefilter(v, cfg, include=not use_triage)  # вилка могла появиться в деталях
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        con.execute("UPDATE vacancies SET description=?, salary_from=?, salary_to=?, currency=?, salary_period=?, extra=?, "
                    "status='ready' WHERE id=?",
                    (v.description, v.salary_from, v.salary_to, v.currency, v.salary_period,
                     json.dumps(v.extra, ensure_ascii=False), v.id))
        con.commit()
        passed += 1
    stats["prefilter_passed"] = passed
    stats["prefilter_total"] = len(rows)
