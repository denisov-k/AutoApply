"""Воронка откликов: что стало с каждым откликом и где отклики работают.

Исход отклика (по всем профилям):
- приглашение: hh invitation/interview, письмо invite или test (тестовое — тоже шаг вперёд);
- отказ: hh discard, письмо reject;
- ответ: живой ответ без решения (вопрос в письме, ответ рекрутёра в Telegram);
- тишина: ничего из этого за SILENCE_DAYS дней; раньше — «ждём».
Автоответ «заявка получена» (ack) и просмотр на hh ответом не считаются: их шлёт система, а не человек.

Разрезы: канал (hh, форма с сервера, форма из Chrome, почта, Telegram), источник, страна, карьерная система формы,
оценка, профиль, было ли письмо. По ним — подсказки, где отклики не работают и куда сдвинуть порог оценки.
Правит владелец (/profile, config.toml); воронка ничего не меняет сама.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from aa import geo, platforms, telegram
from aa.core import db, kv_get
from aa.i18n import tr

log = logging.getLogger("aa.funnel")
SILENCE_DAYS = 14
WINDOW_DAYS = 90
MIN_SENT = 12          # меньше откликов в группе — выводов не делаем
POSITIVE, REJECT, REPLY = "invite", "reject", "reply"


def channel(r) -> str:
    why = (r["status_reason"] or "").lower()
    if r["source"] == "hh" or why.startswith("резюме"):
        return "hh"
    if "с сервера" in why:
        return tr("форма: сервер")
    if "chrome" in why:
        return tr("форма: Chrome")
    if "почт" in why or "письм" in why:
        return tr("почта")
    if "telegram" in why:
        return "Telegram"
    return tr("другое")


def _bucket(score) -> str:
    s = int(score or 0)
    if s >= 90:
        return "90+"
    if s >= 80:
        return "80–89"
    if s >= 70:
        return "70–79"
    return "<70"


def outcomes(con=None, days: int = WINDOW_DAYS) -> list[dict]:
    con = con or db()
    rows = con.execute("SELECT rowid, * FROM vacancies WHERE status IN ('applied','done') AND applied_at > ?",
                       ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"),)).fetchall()
    mail: dict[str, str] = {}
    rank = {"invite": 4, "test": 4, "reject": 3, "question": 2}
    for m in con.execute("SELECT vacancy_id, kind FROM mail_replies WHERE vacancy_id != ''"):
        if m["kind"] in rank and rank[m["kind"]] > rank.get(mail.get(m["vacancy_id"], ""), 0):
            mail[m["vacancy_id"]] = m["kind"]
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        m, st = mail.get(r["id"], ""), r["hh_state"] or ""
        if st in ("invitation", "interview") or m in ("invite", "test"):
            res = POSITIVE
        elif st == "discard" or m == "reject":
            res = REJECT
        elif m == "question" or kv_get(con, f"dm_ping:{r['id']}", "") == "replied":
            res = REPLY
        else:
            try:
                age = now - datetime.fromisoformat(r["applied_at"]).astimezone(timezone.utc)
            except (TypeError, ValueError):
                age = timedelta(days=SILENCE_DAYS)
            res = "silence" if age >= timedelta(days=SILENCE_DAYS) else "waiting"
        ex = json.loads(r["extra"] or "{}")
        cc = sorted(geo.countries_in(r["location"] or ""))
        ats = platforms.by_url(ex.get("form_url") or ex.get("apply_url") or r["url"] or "")
        out.append({"id": r["id"], "title": r["title"], "company": r["company"] or "", "result": res,
                    tr("канал"): channel(r), tr("источник"): r["source"],
                    tr("страна"): cc[0] if len(cc) == 1 else (tr("удалённо") if r["remote"] else tr("неясно")),
                    tr("система"): ats.NAME if ats else "—", tr("оценка"): _bucket(r["score"]),
                    tr("профиль"): r["profile"] or "основной", tr("письмо"): tr("да") if r["letter"] else tr("нет")})
    return out


def table(items: list[dict], dim: str) -> list[dict]:
    """Строки разреза: значение, отправлено, ответили (любой живой ответ), пригласили, отказали; без «ждём»."""
    g: dict[str, dict] = defaultdict(lambda: {"sent": 0, "replied": 0, "invite": 0, "reject": 0, "waiting": 0})
    for x in items:
        row = g[x[dim]]
        row["sent"] += 1
        if x["result"] == "waiting":
            row["waiting"] += 1
        if x["result"] in (POSITIVE, REJECT, REPLY):
            row["replied"] += 1
        if x["result"] == POSITIVE:
            row["invite"] += 1
        if x["result"] == REJECT:
            row["reject"] += 1
    out = [{"value": k, **v} for k, v in g.items()]
    return sorted(out, key=lambda r: -r["sent"])


def _rate(r) -> float:
    """Доля живых ответов от отправленных. Пока много «ждём», она занижена: колонка «Ждём» рядом."""
    return r["replied"] / r["sent"] if r["sent"] else 0.0


def advice(items: list[dict]) -> list[str]:
    """Подсказки по воронке: каналы и источники без ответов, куда сдвинуть порог оценки."""
    tips = []
    for dim in (tr("канал"), tr("источник"), tr("система"), tr("страна")):
        for r in table(items, dim):
            done = r["sent"] - r["waiting"]
            if done >= MIN_SENT and r["replied"] == 0 and r["value"] not in ("—", tr("неясно")):
                tips.append(tr("{p0} «{p1}»: {p2} откликов без единого живого ответа. Стоит снизить приоритет или отключить.",
                               p0=dim, p1=r["value"], p2=done))
    rows = {r["value"]: r for r in table(items, tr("оценка"))}
    hi = [rows[k] for k in ("90+", "80–89") if k in rows]
    lo = [rows[k] for k in ("70–79", "<70") if k in rows]
    hi_done = sum(r["sent"] - r["waiting"] for r in hi)
    lo_done = sum(r["sent"] - r["waiting"] for r in lo)
    if hi_done >= MIN_SENT and lo_done >= MIN_SENT:
        hr = sum(r["replied"] for r in hi) / hi_done
        lr = sum(r["replied"] for r in lo) / lo_done
        if lr >= hr and lr > 0:
            tips.append(tr("Вакансии с оценкой ниже 80 отвечают не хуже ({p0:.0%} против {p1:.0%}): порог отклика можно снизить, откликов станет больше.", p0=lr, p1=hr))
        elif lr == 0 and hr > 0:
            tips.append(tr("Ниже 80 ни одного ответа из {p0}, выше: {p1:.0%}. Порог отклика можно поднять до 80 и не тратить отклики.", p0=lo_done, p1=hr))
    return tips


def text(days: int = WINDOW_DAYS, con=None) -> str:
    items = outcomes(con, days)
    if not items:
        return tr("📊 Воронка: откликов за {p0} дней нет.", p0=days)
    from collections import Counter
    c = Counter(x["result"] for x in items)
    head = tr("📊 <b>Воронка откликов за {p0} дней</b>\nОтправлено {p1} · живой ответ {p2} · приглашения и тесты {p3} · отказы {p4} · тишина {p5} · ждём {p6}",
              p0=days, p1=len(items), p2=c[POSITIVE] + c[REJECT] + c[REPLY], p3=c[POSITIVE], p4=c[REJECT],
              p5=c["silence"], p6=c["waiting"])
    parts = [head]
    for dim in (tr("канал"), tr("источник"), tr("страна"), tr("система"), tr("оценка"), tr("профиль"), tr("письмо")):
        rows = table(items, dim)
        if len(rows) < 2:
            continue
        lines = [f"{tr('Отпр'):>5} {tr('Ответ'):>5} {tr('Пригл'):>5} {tr('Ждём'):>5}    %"]
        for r in rows[:8]:
            lines.append(f"{r['sent']:>5} {r['replied']:>5} {r['invite']:>5} {r['waiting']:>5} {_rate(r):>4.0%}  "
                         f"{telegram.esc(str(r['value']))[:22]}")
        parts.append(f"<b>{dim.capitalize()}</b>\n<pre>" + "\n".join(lines) + "</pre>")
    tips = advice(items)
    if tips:
        parts.append(tr("💡 <b>Что поправить</b> (решаете вы: /profile или config.toml)\n") + "\n".join("• " + t for t in tips))
    parts.append(tr("<i>Ответ: письмо или сообщение от человека (автоответы и просмотры не в счёт). % — доля живых ответов от отправленных; «Ждём» — отправлены меньше {p0} дней назад и пока без ответа, выводы по ним рано.</i>", p0=SILENCE_DAYS))
    return "\n\n".join(parts)
