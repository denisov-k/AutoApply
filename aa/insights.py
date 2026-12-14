"""Исходы откликов (для общей статистики, aa/report.py) и советы, что поправить в критериях; итоги недели в бот.

Исход отклика: приглашение (hh: invitation/interview, письмо: invite), отказ (hh: discard, письмо: reject),
просмотрено без ответа (hh: response, письмо: ack) или неизвестно. Считается за WINDOW_DAYS дней.
Если приглашений набралось достаточно, ИИ сравнивает приглашённые и отклонённые вакансии и предлагает правки
критериев или порога отклика (без автоматической правки: владелец решает сам).
"""
from __future__ import annotations

import html
import time

from aa.core import db, kv_get, kv_set
from aa.i18n import tr
from aa import telegram

WINDOW_DAYS = 60
MIN_INVITES = 3   # меньше — выводы о том, что работает, делать рано
PROMPT = """Кандидат откликается на вакансии автоматически. Ниже вакансии, куда его пригласили, и куда ему отказали
(название | компания | источник | оценка ИИ). Его критерии — в criteria.md ниже.
Что отличает приглашённые от отказов? Предложи 2-4 конкретные правки: какие роли, уровни, источники или порог оценки
стоит изменить в criteria.md или config.toml. Только то, что видно из данных; если данных мало, так и скажи.
Ответь по-русски, списком, без вступления.

===== Приглашения =====
{invites}

===== Отказы =====
{rejects}

===== criteria.md =====
{criteria}"""


def outcomes(con, days: int = WINDOW_DAYS) -> list[dict]:
    from aa.profiles import mine
    cond, arg = mine(con)
    rows = con.execute(f"SELECT id, source, title, company, score, hh_state FROM vacancies WHERE status IN ('applied','done') "
                       f"AND applied_at > datetime('now','-{int(days)} days') AND {cond}", arg).fetchall()
    mail = {}
    try:
        for r in con.execute("SELECT vacancy_id, kind FROM mail_replies WHERE vacancy_id != ''"):
            if r["kind"] in ("invite", "reject", "ack"):
                prev = mail.get(r["vacancy_id"])
                rank = {"invite": 3, "reject": 2, "ack": 1}
                if not prev or rank[r["kind"]] > rank[prev]:
                    mail[r["vacancy_id"]] = r["kind"]
    except Exception:  # noqa: BLE001
        pass
    out = []
    for r in rows:
        st, m = r["hh_state"] or "", mail.get(r["id"], "")
        if st in ("invitation", "interview") or m == "invite":
            res = "invite"
        elif st == "discard" or m == "reject":
            res = "reject"
        elif st == "response" or m == "ack":
            res = "seen"
        else:
            res = "unknown"
        out.append({"source": r["source"], "title": r["title"], "company": r["company"] or "", "score": r["score"] or 0,
                    "result": res})
    return out


def advice(con=None, days: int = WINDOW_DAYS) -> str:
    """Что поправить в критериях: ИИ сравнивает приглашённые и отклонённые отклики. "" если приглашений мало."""
    from aa import llm
    from aa.core import PROFILE
    con = con or db()
    items = outcomes(con, days)
    inv = [x for x in items if x["result"] == "invite"]
    rej = [x for x in items if x["result"] == "reject"]
    if len(inv) < MIN_INVITES:
        return ""
    crit = (PROFILE / "criteria.md").read_text(encoding="utf-8")[:4000] if (PROFILE / "criteria.md").exists() else ""
    fmt = lambda xs: "\n".join(f"{x['title']} | {x['company']} | {x['source']} | {x['score']}" for x in xs[:40])   # noqa: E731
    r = llm.run(PROMPT.format(invites=fmt(inv), rejects=fmt(rej), criteria=crit), "insights", timeout=300, check=False)
    if not (r.ok and r.text.strip()):
        return ""
    return tr("💡 <b>Что поправить</b> (по откликам за {p0} дней; правите вы: /profile или config.toml)\n{p1}",
              p0=days, p1=html.escape(r.text.strip()[:1500]))


def weekly() -> None:
    """Из watch: по понедельникам после 10:00 МСК, раз в неделю."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone(timedelta(hours=3)))
    con = db()
    if now.weekday() != 0 or now.hour < 10:
        return
    if time.time() - float(kv_get(con, "insights_sent", "0") or 0) < 6 * 86400:
        return
    kv_set(con, "insights_sent", str(time.time()))
    from aa.report import stats_text
    if outcomes(con, 7) or outcomes(con):
        telegram.send(tr("🗓 <b>Итоги недели</b>\n\n") + stats_text(con, 7))
        tip = advice(con)
        if tip:
            telegram.send(tip)

