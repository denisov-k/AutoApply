"""Что работает: исходы откликов по источникам, оценкам и ролям, раз в неделю в бот и по /insights.

Исход отклика: приглашение (hh: invitation/interview, письмо: invite), отказ (hh: discard, письмо: reject),
просмотрено без ответа (hh: response, письмо: ack) или неизвестно. Считается за WINDOW_DAYS дней.
Если приглашений набралось достаточно, ИИ сравнивает приглашённые и отклонённые вакансии и предлагает правки
критериев или порога отклика (без автоматической правки: владелец решает сам).
"""
from __future__ import annotations

import html
import time

from .core import db, kv_get, kv_set
from .i18n import tr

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


def outcomes(con) -> list[dict]:
    rows = con.execute(f"SELECT id, source, title, company, score, hh_state FROM vacancies WHERE status IN ('applied','done') "
                       f"AND applied_at > datetime('now','-{WINDOW_DAYS} days')").fetchall()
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


def _bucket(score: int) -> str:
    return "80+" if score >= 80 else ("70-79" if score >= 70 else "60-69" if score >= 60 else "<60")


def _table(items: list[dict], key) -> list[str]:
    groups: dict = {}
    for x in items:
        g = groups.setdefault(key(x), {"n": 0, "invite": 0, "reject": 0, "seen": 0})
        g["n"] += 1
        if x["result"] in g:
            g[x["result"]] += 1
    lines = []
    for name, g in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
        lines.append(f"{name:<14}{g['n']:>4}{g['invite']:>6}{g['reject']:>6}{g['seen']:>6}")
    return lines


def report(con=None, with_advice: bool = True) -> str:
    from . import bot
    from .registry import TITLES
    con = con or db()
    items = outcomes(con)
    if not items:
        return tr("📈 За {p0} дней откликов не было.", p0=WINDOW_DAYS)
    inv = [x for x in items if x["result"] == "invite"]
    rej = [x for x in items if x["result"] == "reject"]
    head = f"{tr('Группа'):<14}{tr('Всего'):>4}{tr('Пригл'):>6}{tr('Отказ'):>6}{tr('Смотр'):>6}"
    lines = [tr("📈 <b>Что работает</b> · отклики за {p0} дней: {p1}, приглашений {p2}, отказов {p3}",
                p0=WINDOW_DAYS, p1=len(items), p2=len(inv), p3=len(rej)),
             "", tr("<b>По источникам</b>"), "<pre>" + bot._e("\n".join([head] + _table(items, lambda x: TITLES.get(x["source"], x["source"])[:13]))) + "</pre>",
             tr("<b>По оценке ИИ</b>"), "<pre>" + bot._e("\n".join([head] + _table(items, lambda x: _bucket(x["score"])))) + "</pre>"]
    unknown = sum(1 for x in items if x["result"] == "unknown")
    if unknown:
        lines.append(tr("Без ответа и без статуса: {p0} (формы и Telegram редко сообщают исход).", p0=unknown))
    if inv:
        lines += ["", tr("<b>Приглашения</b>")] + [f"• {bot._e(x['title'][:60])} — {bot._e(x['company'][:30])} ({x['score']})" for x in inv[:8]]
    if not with_advice:
        return "\n".join(lines)
    if len(inv) < MIN_INVITES:
        lines += ["", tr("Приглашений пока {p0}: делать выводы о том, что работает, рано. Советы появятся с {p1} приглашений.",
                         p0=len(inv), p1=MIN_INVITES)]
        return "\n".join(lines)
    from . import llm
    from .core import PROFILE
    crit = (PROFILE / "criteria.md").read_text(encoding="utf-8")[:4000] if (PROFILE / "criteria.md").exists() else ""
    fmt = lambda xs: "\n".join(f"{x['title']} | {x['company']} | {x['source']} | {x['score']}" for x in xs[:40])   # noqa: E731
    r = llm.run(PROMPT.format(invites=fmt(inv), rejects=fmt(rej), criteria=crit), "insights", timeout=300, check=False)
    if r.ok and r.text.strip():
        lines += ["", tr("💡 <b>Что поправить</b> (правите вы: /profile или config.toml)"), html.escape(r.text.strip()[:1500])]
    return "\n".join(lines)


def weekly() -> None:
    """Из watch: по понедельникам после 10:00 МСК, раз в неделю."""
    from datetime import datetime, timedelta, timezone
    from . import bot
    now = datetime.now(timezone(timedelta(hours=3)))
    con = db()
    if now.weekday() != 0 or now.hour < 10:
        return
    if time.time() - float(kv_get(con, "insights_sent", "0") or 0) < 6 * 86400:
        return
    kv_set(con, "insights_sent", str(time.time()))
    if outcomes(con):
        bot.send(report(con))

