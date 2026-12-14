"""Вакансия по ссылке: владелец присылает боту ссылку на любую вакансию, бот её читает, оценивает и ставит в очередь.

hh.ru — через API hh (отклик кнопкой «Откликнуться»). Остальное — текст страницы (разметка JobPosting, если есть).
Оценка та же, что в поиске (brain.score_batch); письмо пишется всегда, раз вакансию выбрал сам владелец.
Подходит по оценке — сразу в очередь с карточкой; не подходит — карточка с причиной и кнопкой «В очередь всё равно».
Дальше обычный путь: форма на сайте (forms-auto), письмо на почту, отклик на hh или вручную, если отклик внутри площадки.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re

from bs4 import BeautifulSoup

from aa.core import Vacancy, db, load_config, set_status
from aa.vacancies import upsert_vacancy
from aa.i18n import tr
from aa import telegram
from aa.bot import cards as bot_cards

log = logging.getLogger("aa.apply.linkadd")
URL_RE = re.compile(r"^\s*(https?://\S+)\s*$")
HH_RE = re.compile(r"(?:^|[/.])hh\.(?:ru|kz|uz|by)/vacancy/(\d+)", re.I)


def is_link(text: str) -> str:
    m = URL_RE.match(text or "")
    return m.group(1) if m else ""


def _page(url: str) -> Vacancy | None:
    from aa.collectors import common
    from aa.collectors.common import http_client
    with http_client() as c:
        r = c.get(url, follow_redirects=True)
    if r.status_code != 200:
        return None
    final = str(r.url)
    soup = BeautifulSoup(r.text, "html.parser")
    title = company = location = ""
    for s in soup.find_all("script", type="application/ld+json"):   # JobPosting: название, компания, место
        try:
            data = json.loads(s.string or "")
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            if isinstance(d, dict) and d.get("@type") == "JobPosting":
                title = d.get("title") or title
                org = d.get("hiringOrganization") or {}
                company = (org.get("name") if isinstance(org, dict) else "") or company
                loc = d.get("jobLocation") or {}
                loc = loc[0] if isinstance(loc, list) and loc else loc
                addr = (loc.get("address") or {}) if isinstance(loc, dict) else {}
                location = ", ".join(x for x in (addr.get("addressLocality"), addr.get("addressCountry")) if isinstance(x, str))
    if not title:
        og = soup.find("meta", property="og:title")
        title = (og.get("content") if og else "") or (soup.title.string if soup.title and soup.title.string else "")
    text, _ = common.page_text(final)
    if not text:
        return None
    extra = {"apply_url": final, "owner_request": True}
    if common.platform_of(final):
        extra["platform_apply"] = common.platform_of(final)   # отклик внутри площадки: отправляет владелец
    return Vacancy(id=f"link:{hashlib.sha1(final.encode()).hexdigest()[:16]}", source="link", url=final,
                   title=title.strip()[:200] or final, company=company.strip()[:200], location=location[:200],
                   description=text[:6000], extra=extra)


def _hh(hh_id: str) -> Vacancy | None:
    from aa.apply import hh
    t = hh.tool()
    v = hh.to_vacancy(hh.details(t, hh_id))
    v = hh.enrich(t, v)
    v.extra["owner_request"] = True
    return v


def add(url: str) -> None:
    """Прочитать, оценить и поставить в очередь. Всё сообщает владельцу в бот."""
    from aa.scoring import brain
    con = db()
    try:
        m = HH_RE.search(url)
        v = _hh(m.group(1)) if m else _page(url)
    except Exception as e:  # noqa: BLE001
        log.warning("ссылка %s: %s", url, e)
        v = None
    if not v:
        telegram.send(tr("😕 Не получилось прочитать вакансию по ссылке: страница не открылась или требует входа. "
                    "Пришлите текст вакансии сообщением: /ai оцени вакансию <текст>"))
        return
    old = con.execute("SELECT rowid, status FROM vacancies WHERE id=?", (v.id,)).fetchone()
    if old and old["status"] in ("applied", "done"):
        telegram.send(tr("✅ На эту вакансию отклик уже отправлен."))
        return
    upsert_vacancy(con, v)
    con.commit()
    try:
        res = brain.score_batch([v], tag="link")[0]
    except Exception as e:  # noqa: BLE001
        telegram.send(tr("😕 Не получилось оценить вакансию: {p0}. Попробуйте позже.", p0=html.escape(str(e)[:200])))
        return
    lim = load_config()["limits"]
    s = int(res.get("score") or 0)
    good = s >= lim["min_score_apply"] and bool(res.get("is_vacancy", True)) and (res.get("letter") or "").strip()
    company = (res.get("company") or "").strip()[:200] or v.company
    title = (res.get("title") or "").strip()[:200] or v.title
    con.execute("UPDATE vacancies SET title=?, company=?, score=?, verdict=?, resume_variant=?, lang=?, letter=?, brain=? WHERE id=?",
                (title, company, s, "go" if good else "no", res.get("resume_variant") or "B", res.get("lang") or "ru",
                 res.get("letter") or "", json.dumps(res, ensure_ascii=False), v.id))
    set_status(con, v.id, "queued" if good else "rejected", "" if good else (res.get("reason") or "")[:300])
    con.commit()
    row = con.execute("SELECT rowid,* FROM vacancies WHERE id=?", (v.id,)).fetchone()
    body, buttons = bot_cards.vacancy_card(row)
    if good:
        head = tr("📥 <b>Вакансия по ссылке в очереди</b> · оценка {p0}\n", p0=s)
    else:
        head = tr("🤔 <b>Вакансия по ссылке не подошла</b> · оценка {p0}\n", p0=s)   # причина есть в карточке
        buttons = [[(tr("📥 В очередь всё равно"), f"lk:queue:{row['rowid']}")]] + (buttons or [])
    mid = telegram.send(head + body, buttons)
    if mid:   # очередь не пришлёт эту карточку второй раз
        con.execute("UPDATE vacancies SET tg_message_id=? WHERE id=?", (mid, v.id))
        con.commit()


def force_queue(rowid: str) -> str:
    con = db()
    row = con.execute("SELECT id, letter FROM vacancies WHERE rowid=?", (rowid,)).fetchone()
    if not row:
        return tr("не найдено")
    if not (row["letter"] or "").strip():
        return tr("нет письма: пришлите ссылку ещё раз")
    set_status(con, row["id"], "queued", "по просьбе владельца")
    con.commit()
    return tr("📥 в очереди")
