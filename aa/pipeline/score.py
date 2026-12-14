"""Этап 3: ИИ-оценка и письма, пороги [limits], дубли уже одобренных."""
from __future__ import annotations

import json
import logging
import re
from aa.scoring import brain
from aa.core import APPROVED, sql_in, db
from aa.vacancies import row_to_vac

log = logging.getLogger("aa.pipeline.score")


def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", (s or "").lower().replace("ё", "е"))


def _find_duplicate(con, vid: str, company: str, title: str) -> str | None:
    """Та же компания и то же название среди уже одобренных за 14 дней (вакансию часто репостят несколько каналов)."""
    c, t = _norm(company), _norm(title)
    if not c or not t:
        return None
    rows = con.execute(
        "SELECT id, company, title FROM vacancies WHERE id<>? AND company<>'' "
        f"AND status IN {sql_in(APPROVED)} AND found_at > datetime('now','-14 days')",
        (vid,)).fetchall()
    for r in rows:
        if _norm(r["company"]) == c and _norm(r["title"]) == t:
            return r["id"]
    return None


def score(cfg: dict, stats: dict, errors: list[str]) -> None:
    con = db()
    lim = cfg["limits"]
    rows = con.execute("SELECT * FROM vacancies WHERE status='ready' ORDER BY "
                       "CASE source WHEN 'hh' THEN 0 WHEN 'tg' THEN 1 ELSE 2 END, found_at DESC").fetchall()
    rows = rows[: lim["brain_batch_size"] * lim["max_brain_batches"]]  # hh и tg идут первыми
    scored = 0
    for i in range(0, len(rows), lim["brain_batch_size"]):
        batch = [row_to_vac(r) for r in rows[i:i + lim["brain_batch_size"]]]
        try:
            results = brain.score_batch(batch, tag=f"score{i // lim['brain_batch_size']}", cfg=cfg)
        except Exception as e:  # noqa: BLE001
            errors.append(f"ИИ-оценка: {type(e).__name__}: {str(e)[:200]}")
            log.exception("brain")
            break
        for v, res in zip(batch, results):
            s = int(res.get("score") or 0)
            need = lim["min_score_no_salary"] if res.get("salary_ok") == "unknown" else lim["min_score_apply"]
            if v.source == "tg":
                need = cfg["telegram"].get("min_score", need)
            good = bool(res.get("is_vacancy", True)) and s >= need and res.get("salary_ok") != "no" and (res.get("letter") or "").strip()
            # Компания и название от ИИ: у постов из Telegram при сборе их нет, поэтому дедуп в upsert их не ловит
            company = (res.get("company") or "").strip()[:200]
            title = (res.get("title") or "").strip()[:200]
            if v.source != "hh" and company and title:
                con.execute("UPDATE vacancies SET company=?, title=? WHERE id=?", (company, title, v.id))
            dup = _find_duplicate(con, v.id, company or v.company, title or v.title) if good else None
            if dup:
                con.execute("UPDATE vacancies SET score=?, verdict='no', letter=?, brain=?, status='rejected', status_reason=? WHERE id=?",
                            (s, res.get("letter") or "", json.dumps(res, ensure_ascii=False), f"дубль {dup}", v.id))
                stats["duplicates"] = stats.get("duplicates", 0) + 1
                scored += 1
                continue
            con.execute("UPDATE vacancies SET score=?, verdict=?, resume_variant=?, lang=?, letter=?, brain=?, status=?, status_reason=? WHERE id=?",
                        (s, "go" if good else "no", res.get("resume_variant") or "B", res.get("lang") or "ru",
                         res.get("letter") or "", json.dumps(res, ensure_ascii=False),
                         "scored" if good else "rejected", "" if good else (res.get("reason") or "")[:300], v.id))
            scored += 1
        con.commit()
    stats["scored"] = scored
