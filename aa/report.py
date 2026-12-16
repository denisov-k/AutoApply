"""Сводки: отчёт запуска, статистика воронки, итоги недели в бот."""
from __future__ import annotations

import logging
import sqlite3
import time

from aa import profiles, telegram
from aa.apply.route import apply_route
from aa.core import APPROVED, db, kv_get, kv_set, sql_in
from aa.i18n import N_, tr
from aa.insights import MIN_INVITES, advice, outcomes

log = logging.getLogger("aa.report")
CHANNELS = (("hh", "hh"), ("Telegram", "tg"), (N_("Сайты"), None))   # None = все остальные источники
GOOD = sql_in(APPROVED)


def stats_text(con: sqlite3.Connection, days: int = 7) -> str:
    """Один отчёт за N дней: воронка и исходы откликов по каналам, исходы по оценке ИИ, что ждёт владельца."""
    since = f"datetime('now','-{int(days)} days')"
    res = outcomes(con, days)
    pcond, parg = profiles.mine(con)
    rows = []
    for name, src in CHANNELS:
        name = tr(name)
        cond, arg = ("source=?", (src,)) if src else ("source NOT IN ('hh','tg')", ())
        cond, arg = f"{cond} AND {pcond}", (*arg, *parg)

        def one(extra: str) -> int:
            return con.execute(f"SELECT count(*) FROM vacancies WHERE {cond} AND {extra}", arg).fetchone()[0]

        mine = [x for x in res if (x["source"] == src if src else x["source"] not in ("hh", "tg"))]
        rows.append((name, one(f"found_at > {since}"), one(f"found_at > {since} AND status IN {GOOD}"), len(mine),
                     sum(x["result"] == "invite" for x in mine), sum(x["result"] == "reject" for x in mine),
                     one("status IN ('queued','scored','tg_auto','mail_auto')")))
    widths = (6, 6, 5, 6, 6, 5)
    table = [f"{tr('Канал'):<9}" + "".join(f"{h:>{w}}" for h, w in zip(
        (tr("Найд"), tr("Подош"), tr("Откл"), tr("Пригл"), tr("Отказ"), tr("Ждёт")), widths))]
    table += [f"{r[0][:8]:<9}" + "".join(f"{v:>{w}}" for v, w in zip(r[1:], widths)) for r in rows]
    table.append(f"{tr('Итого'):<9}" + "".join(f"{sum(r[i + 1] for r in rows):>{w}}" for i, w in enumerate(widths)))
    who = ""
    if len(set(profiles.names()) | {profiles.active(con)}) > 1:
        who = tr(" · профиль «{p0}»", p0=profiles.active(con).replace("<", "&lt;"))
    lines = [tr("📊 <b>Статистика за {p0} дней</b>", p0=days) + who, "<pre>" + "\n".join(table) + "</pre>",
             tr("Найд: новые вакансии. Подош: прошли оценку. Откл: отклик отправлен. Пригл / Отказ: ответы на эти "
                "отклики. Ждёт: в очереди сейчас.")]
    if res:
        buckets = {}
        for x in res:
            b = "80+" if x["score"] >= 80 else ("70-79" if x["score"] >= 70 else "60-69" if x["score"] >= 60 else "<60")
            g = buckets.setdefault(b, [0, 0, 0])
            g[0] += 1
            g[1] += x["result"] == "invite"
            g[2] += x["result"] == "reject"
        sc = [f"{tr('Оценка'):<9}{tr('Откл'):>5}{tr('Пригл'):>6}{tr('Отказ'):>6}"]
        sc += [f"{b:<9}{g[0]:>5}{g[1]:>6}{g[2]:>6}" for b, g in sorted(buckets.items(), key=lambda kv: "80+ 70-79 60-69 <60".split().index(kv[0]))]
        # «<» экранируется после выравнивания: иначе «&lt;» считался бы в ширину строки и сдвигал колонки
        lines += ["", tr("<b>По оценке ИИ</b>"), "<pre>" + "\n".join(sc).replace("<", "&lt;") + "</pre>"]
        unknown = sum(x["result"] == "unknown" for x in res)
        if unknown:
            lines.append(tr("Исход неизвестен у {p0} откликов: формы и Telegram редко сообщают результат.", p0=unknown))
        fast = con.execute("SELECT count(*) FROM vacancies WHERE hh_state='discard' AND applied_at > " + since +
                           f" AND (julianday(hh_state_at)-julianday(applied_at))*24 < 2 AND {pcond}", parg).fetchone()[0]
        if fast:
            lines.append(tr("Автоотказ на hh в первые 2 часа: {p0}.", p0=fast))
        invites = sum(x["result"] == "invite" for x in res)
        if invites < MIN_INVITES:
            lines.append(tr("Советы, что поправить в критериях, появятся с {p0} приглашений (сейчас {p1}).",
                            p0=MIN_INVITES, p1=invites))
    drafts = con.execute(f"SELECT count(*) FROM chat_replies WHERE status='pending' AND {pcond}", parg).fetchone()[0]
    if drafts:
        lines.append(tr("\nОтветов HR ждут вашего подтверждения: {p0}", p0=drafts))
    return "\n".join(lines)


def incidents_text(con: sqlite3.Connection, days: int = 7, limit: int = 15) -> str:
    """Журнал инцидентов за N дней: сводка по категориям + последние записи. Для периодического разбора."""
    window = f"ts > datetime('now','-{int(days)} days')"
    total = con.execute(f"SELECT count(*) FROM incidents WHERE {window}").fetchone()[0]
    lines = [tr("🧯 <b>Инциденты за {p0} дн.</b> (всего {p1})", p0=days, p1=total)]
    if not total:
        lines.append(tr("Чисто — ни одного инцидента 🎉"))
        return "\n".join(lines)
    by_cat = con.execute(
        f"SELECT category, severity, count(*) c, max(ts) last FROM incidents WHERE {window} "
        "GROUP BY category ORDER BY c DESC"
    ).fetchall()
    sev_icon = {"high": "🔴", "medium": "🟡", "low": "⚪"}
    lines.append(tr("\n<b>По категориям:</b>"))
    for r in by_cat:
        lines.append(tr("{p0} {p1}: {p2} (посл. {p3})", p0=sev_icon.get(r['severity'], '•'), p1=r['category'], p2=r['c'], p3=r['last'][:16]))
    recent = con.execute(
        f"SELECT ts, category, source, message FROM incidents WHERE {window} ORDER BY ts DESC LIMIT {int(limit)}"
    ).fetchall()
    lines.append(tr("\n<b>Последние:</b>"))
    for r in recent:
        lines.append(f"{r['ts'][:16]} [{r['category']}/{r['source']}] {r['message'][:120]}")
    return "\n".join(lines)


def run_item(stats: dict, errors: list[str], dry: bool, took: float) -> dict:
    """Итог цепочки одного профиля для общей сводки (aa/digest): счёт по каналам за время этой цепочки."""
    from datetime import datetime, timedelta, timezone
    con = db()
    start = (datetime.now(timezone.utc) - timedelta(seconds=took + 5)).isoformat(timespec="seconds")
    new = stats.get("new") or {}

    def cond(src):
        return "source=?" if src else "source NOT IN ('hh','tg')"

    rows = []
    for name, src in CHANNELS:
        arg = (src,) if src else ()
        found = new.get(src, 0) if src else sum(v for k, v in new.items() if k not in ("hh", "tg"))
        fit = con.execute(f"SELECT count(*) FROM vacancies WHERE {cond(src)} AND found_at>=? AND status IN {GOOD}", arg + (start,)).fetchone()[0]
        sent = con.execute(f"SELECT count(*) FROM vacancies WHERE {cond(src)} AND applied_at>=? AND status IN ('applied','done')", arg + (start,)).fetchone()[0]
        rows.append([name, found, fit, sent])
    keep = ("cards_sent", "chats_need_you", "hh_new_invitations", "hh_new_discards")
    return {"profile": profiles.active(con), "dry": dry, "took": took, "rows": rows, "errors": list(errors),
            "stats": {k: stats[k] for k in keep if k in stats}}


def combined(items: list[dict], con=None) -> tuple[str, list]:
    """Одно сообщение о прогоне всех профилей: счёт (по каналам или по профилям), что ждёт владельца, ответы hh."""
    from collections import Counter
    from datetime import datetime, timedelta, timezone
    con = con or db()
    msk = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M")
    took = sum(x.get("took", 0) for x in items)
    dry = any(x.get("dry") for x in items)
    head = tr("🤖 <b>Поиск{p0}</b> · {p1} · {p2} мин", p0=' (DRY-RUN)' if dry else '', p1=msk, p2=max(1, int(took // 60)))
    if len(items) == 1:
        rows = items[0]["rows"]
        table = [tr("Канал     Новых Подошло Ушло   ")] + [f"{tr(n):<9}{f:>6}{g:>8}{s_:>5}" for n, f, g, s_ in rows]
        table.append(f"{tr('Итого'):<9}{sum(r[1] for r in rows):>6}{sum(r[2] for r in rows):>8}{sum(r[3] for r in rows):>5}")
    else:
        table = [tr("Профиль   Новых Подошло Ушло   ")]
        for x in items:
            r = x["rows"]
            table.append(f"{x['profile'][:9]:<9}{sum(v[1] for v in r):>6}{sum(v[2] for v in r):>8}{sum(v[3] for v in r):>5}")
    lines = [head, "<pre>" + "\n".join(table) + "</pre>"]
    st = Counter()
    chats_need: list[str] = []
    errors: list[str] = []
    for x in items:
        st.update({k: v for k, v in x["stats"].items() if isinstance(v, int)})
        chats_need += [c for c in x["stats"].get("chats_need_you") or [] if c not in chats_need]
        errors += [e for e in x["errors"] if e not in errors]
    wait = waiting_lines(con, st.get("cards_sent", 0))
    if chats_need:
        wait.append(tr("🙋 Ответить самому в чатах hh (https://hh.ru/applicant/negotiations):\n")
                    + "\n".join(f"   • {telegram.esc(c)}" for c in chats_need[:10]))
    lines.append(tr("\n<b>Ждёт вас</b>\n") + ("\n".join(wait) if wait else tr("ничего")))
    hh = dict(con.execute("SELECT hh_state, count(*) FROM vacancies WHERE hh_state IS NOT NULL GROUP BY 1").fetchall())
    news = ""
    if st.get("hh_new_invitations") or st.get("hh_new_discards"):
        news = tr(" (за прогон: +{p0} приглаш., +{p1} отказ.)", p0=st.get('hh_new_invitations', 0), p1=st.get('hh_new_discards', 0))
    lines.append(tr("\n<b>Ответы на hh</b>\nБез ответа {p0} · приглашений {p1} · отказов {p2}{p3}", p0=hh.get('response', 0),
                    p1=hh.get('invitation', 0) + hh.get('interview', 0), p2=hh.get('discard', 0), p3=news))
    if errors:
        lines.append(tr("\n⚠️ <b>Проблемы</b>\n") + "\n".join(f"• {telegram.esc(e)}" for e in errors[:12]))
    n = owner_count(con)
    buttons = [[(tr("📥 Очередь ({p0})", p0=n), "mn:queue:")]] if n else []
    return "\n".join(lines), buttons


def owner_count(con) -> int:
    """Сколько ждёт именно владельца: очередь без форм, которые сервер отправит сам, плюс ответы HR."""
    from aa import vacancies
    from aa.replies import hh_chats
    return len(vacancies.owner_queue(con)) + len(hh_chats.chats_waiting(con))


def waiting_lines(con, fresh: int = 0) -> list[str]:
    """«Ждёт вас»: только то, где нужен владелец; формы, которые сервер отправит сам, отдельной строкой."""
    from collections import Counter
    from aa import vacancies
    wait = []
    q = vacancies.owner_queue(con)
    if q:
        by = Counter(apply_route(r) for r in q)
        parts = [f"{label} {by[k]}" for k, label in (("dm", tr("личка")), ("form", tr("формы")), ("email", tr("почта")),
                                                    ("hh", tr("уйдут через hh")), ("none", tr("без контакта"))) if by[k]]
        wait.append(tr("📥 Очередь: {p0}", p0=len(q)) + f" · {', '.join(parts)} · /queue")
    drafts = con.execute("SELECT count(*) FROM chat_replies WHERE status IN ('pending','alerted')").fetchone()[0]
    if drafts:
        wait.append(tr("💬 Ответы HR: {p0}", p0=drafts))
    wait += deadline_lines(con)
    auto = len(vacancies.server_queue(con))
    if auto:
        wait.append(tr("🤖 Сервер отправит сам: форм {p0}", p0=auto))
    if fresh:
        wait.append(tr("🆕 Новых в очереди за прогон: {p0}", p0=fresh))
    return wait


def deadline_lines(con, days: int = 2) -> list[str]:
    """Переписки hh без ответа владельца, где работодатель назвал срок: скоро или уже прошёл."""
    from datetime import date
    from aa.replies import hh_chats
    out = []
    for r in con.execute("SELECT vacancy, question FROM chat_replies WHERE status IN ('alerted','pending')").fetchall():
        due = hh_chats.deadline((r["question"] or "")[-1500:])
        if due and (due - date.today()).days <= days:
            late = due < date.today()
            out.append(tr("⏰ {p0}: {p1} {p2}", p0=telegram.esc(clip_text(r["vacancy"], 60)),
                          p1=tr("срок прошёл") if late else tr("срок"), p2=due.strftime("%d.%m")))
    return out


def clip_text(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[:n - 1] + "…"


def summary(stats: dict, errors: list[str], dry: bool, took: float) -> str:
    """Отчёт одного прогона (без общей сводки): тот же вид, что в aa/digest."""
    return combined([run_item(stats, errors, dry, took)])[0]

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
        try:
            from aa import funnel
            telegram.send(funnel.text())   # где отклики работают: каналы, источники, страны, порог оценки
        except Exception as e:  # noqa: BLE001
            log.warning("воронка: %s", e)
        tip = advice(con)
        if tip:
            telegram.send(tip)


def last_run(con):
    """Последний завершённый прогон: started_at, stats (JSON), errors. None — прогонов ещё не было."""
    return con.execute("SELECT started_at, stats, errors FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
