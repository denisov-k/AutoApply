"""Автоотклики в Telegram: личное сообщение рекрутеру с аккаунта владельца (Telethon).

Безопасность аккаунта: только контакт из самого поста, одному человеку не чаще раза в 14 дней,
темп dm_per_hour / dm_per_day, только в рабочие часы, при PeerFlood/FloodWait — пауза на сутки.
"""
from __future__ import annotations

import json

import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone

from .core import ROOT, SECRETS, db, kv_get, kv_set, now_iso, set_status

log = logging.getLogger("aa.tg_dm")
MSK = timezone(timedelta(hours=3))
SESSION = SECRETS / "tg_user"
RESUME_PDF = ROOT / "profile" / "resume.pdf"   # PDF-резюме для первых сообщений рекрутерам
# @username не внутри email (перед @ нет буквы/точки), либо ссылка t.me/username
USER_RE = re.compile(r"(?:(?<![\w.])@|t\.me/)([A-Za-z][A-Za-z0-9_]{4,31})\b")
CHANNEL_LIKE = re.compile(r"(jobs?|vacanc\w*|vakans\w*|_it|it_|feed|career|channel|chat|news|hr_?bot|rabota|work|remote\w*|proglib\w*|relocat\w*)$", re.I)


def _known_channels() -> set[str]:
    from .core import ROOT
    p = ROOT / "channels.txt"
    if not p.exists():
        return set()
    return {l.split("#", 1)[0].strip().lstrip("@").lower() for l in p.read_text(encoding="utf-8").splitlines() if l.split("#", 1)[0].strip()}


def configured() -> bool:
    return bool(os.environ.get("TG_API_ID") and os.environ.get("TG_API_HASH"))


def client():
    from telethon.sync import TelegramClient
    return TelegramClient(str(SESSION), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])


def recruiter_username(contact: str, channel: str) -> str | None:
    """Первый @username из поста, который похож на человека (не канал, не бот)."""
    known = _known_channels() | {(channel or "").lower()}
    for m in USER_RE.finditer(contact or ""):
        u = m.group(1)
        low = u.lower()
        if (low in known or low.endswith("bot") or low in ("joinchat", "share", "addlist", "s")
                or CHANNEL_LIKE.search(low)):
            continue
        return u
    return None


def _sent_times(con) -> list[float]:
    raw = kv_get(con, "dm_times", "") or ""
    return [float(x) for x in raw.split(",") if x]


def _can_send(con, cfg: dict) -> tuple[bool, str]:
    tg = cfg["telegram"]
    pause = float(kv_get(con, "dm_pause_until", "0") or 0)
    if time.time() < pause:
        return False, "пауза после ограничения Telegram"
    start, end = (int(x) for x in tg.get("dm_hours", "11-19").split("-"))
    hour = datetime.now(MSK).hour
    if not (start <= hour < end):
        return False, "вне рабочих часов"
    times = [t for t in _sent_times(con) if time.time() - t < 86400]
    if len(times) >= tg.get("dm_per_day", 25):
        return False, "дневной лимит"
    if len([t for t in times if time.time() - t < 3600]) >= tg.get("dm_per_hour", 5):
        return False, "часовой лимит"
    return True, ""


def SKIPPABLE(tge) -> tuple:
    names = ("UsernameInvalidError", "UsernameNotOccupiedError", "UserPrivacyRestrictedError",
             "PrivacyPremiumRequiredError", "UserIsBlockedError", "InputUserDeactivatedError",
             "ChatWriteForbiddenError", "ChatAdminRequiredError", "ChannelPrivateError", "PeerIdInvalidError")
    return (ValueError,) + tuple(getattr(tge, n) for n in names if hasattr(tge, n))


def send_pending(cfg: dict, stats: dict, errors: list[str], max_now: int = 2) -> None:
    """Отправляет до max_now сообщений из очереди 'tg_auto' (вызывается из watch каждые 15 мин)."""
    if not configured() or not SESSION.with_suffix(".session").exists():
        return
    from telethon import errors as tge

    con = db()
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='tg_auto' ORDER BY score DESC").fetchall()
    pings = _ping_candidates(con, cfg)
    talks = _talk_rows(con)
    if not rows and not pings and not talks:
        return
    # run и watch вызывают отправку одновременно — без замка оба брали одну очередь и писали
    # рекрутеру дважды (29.10). Замок на весь проход + атомарный захват строки ниже.
    lock = SECRETS.parent / "work" / "tg_dm.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 3600:
        stats["dm_wait"] = "отправка уже идёт в другом процессе"
        return
    lock.write_text(str(os.getpid()))
    try:
        with client() as c:
            _send_rows(c, con, rows, cfg, stats, errors, max_now, tge)
            _send_pings(c, con, pings, cfg, stats, errors, tge)
            _reply_incoming(c, con, talks, cfg, stats, errors)
    finally:
        lock.unlink(missing_ok=True)


def _send_rows(c, con, rows, cfg: dict, stats: dict, errors: list[str], max_now: int, tge) -> None:
    sent = 0
    for r in rows:
        ok, why = _can_send(con, cfg)
        if not ok or sent >= max_now:
            stats["dm_wait"] = why or "лимит тика"
            break
        import json
        extra = json.loads(r["extra"] or "{}")
        user = extra.get("dm_user")
        last = kv_get(con, f"dm_user:{user.lower()}", "") if user else ""
        if not user or (last and time.time() - float(last) < 14 * 86400):
            set_status(con, r["id"], "queued", "уже писали этому рекрутеру — проверьте вручную" if user else "нет контакта")
            continue
        # Писать только человеку: в постах бывают каналы (@updatemycv) и боты
        try:
            ent = c.get_entity(user)
        except Exception:  # noqa: BLE001
            ent = None
        if ent is None or type(ent).__name__ != "User" or getattr(ent, "bot", False):
            set_status(con, r["id"], "queued", f"@{user} — не человек (канал/бот/нет такого), писать некому")
            continue
        # Захват строки: если её уже забрал другой процесс — пропускаем
        cur = con.execute("UPDATE vacancies SET status='tg_sending' WHERE id=? AND status='tg_auto'", (r["id"],))
        con.commit()
        if cur.rowcount == 0:
            continue
        try:
            # Письмо — подписью к PDF-резюме, одним сообщением: без резюме рекрутер переспрашивает или пропускает
            if RESUME_PDF.exists():
                c.send_file(user, str(RESUME_PDF), caption=r["letter"])
            else:
                c.send_message(user, r["letter"])
        except (tge.PeerFloodError, tge.FloodWaitError) as e:
            set_status(con, r["id"], "tg_auto", r["status_reason"] or "")
            kv_set(con, "dm_pause_until", str(time.time() + 86400))
            errors.append(f"Telegram ограничил отправку ({type(e).__name__}) — автоотклики в TG на паузе 24 ч")
            from . import bot
            bot.send(f"⚠️ Telegram ограничил отправку сообщений ({type(e).__name__}). Автоотклики в TG на паузе 24 часа.")
            break
        except SKIPPABLE(tge) as e:
            set_status(con, r["id"], "queued", f"не удалось написать @{user}: {type(e).__name__}")
            continue
        except Exception as e:  # noqa: BLE001 — не оставляем строку висеть в tg_sending
            set_status(con, r["id"], "queued", f"ошибка отправки @{user}: {type(e).__name__}: {e}"[:300])
            errors.append(f"TG @{user}: {type(e).__name__}")
            continue
        now = time.time()
        kv_set(con, "dm_times", ",".join(str(t) for t in (_sent_times(con) + [now])[-200:]))
        kv_set(con, f"dm_user:{user.lower()}", str(now))
        set_status(con, r["id"], "applied", f"написал @{user} в Telegram", applied_at=now_iso())
        sent += 1
        time.sleep(random.uniform(20, 60))
    stats["dm_sent"] = stats.get("dm_sent", 0) + sent


# ---------------------------------------------------------------- пинг без ответа

PINGS = [   # 11.11: напоминаем каждый день 14 дней, пока рекрутер молчит
    "Здравствуйте! Подскажите, удалось посмотреть моё резюме по вакансии {title}? Буду рад созвониться в удобное время.",
    "Здравствуйте! Напомню о себе по вакансии {title}, актуален ли ещё поиск? Готов созвониться, когда вам удобно.",
    "Добрый день! Возвращаюсь к вакансии {title}. Если позиция открыта, буду рад коротко пообщаться.",
    "Здравствуйте! Есть ли новости по вакансии {title}? Могу ответить на вопросы здесь или созвониться.",
    "Добрый день! Мне очень интересна вакансия {title}. Если нужно что-то дополнительно рассказать, напишите, отвечу сразу.",
    "Здравствуйте! Подскажите, на каком этапе рассмотрение моего резюме по вакансии {title}? Буду благодарен за любую обратную связь.",
    "Добрый день! Напоминаю о себе по вакансии {title}. Готов пройти тестовое или показать примеры проектов, если это поможет.",
]
PING_PREFIXES = tuple(p.split("{title}")[0][:30] for p in PINGS)


def _ping_state(con, rid) -> dict:
    raw = kv_get(con, f"dm_ping:{rid}") or ""
    if raw in ("replied", "manual", "failed"):
        return {"stop": raw}
    if raw.startswith("{"):
        return json.loads(raw)
    if raw and raw != "sending":   # старый формат: дата единственного пинга
        return {"n": 1, "last": raw[:10]}
    return {}


def _ping_candidates(con, cfg: dict) -> list:
    """Наши сообщения в Telegram старше ping_after_days без пинга (ответ проверяется при отправке)."""
    days = cfg["telegram"].get("ping_after_days", 1)
    rows = con.execute(
        "SELECT * FROM vacancies WHERE source='tg' AND status='applied' AND status_reason LIKE 'написал @% в Telegram' "
        "AND applied_at < ? AND applied_at > ?",
        ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"),
         (datetime.now(timezone.utc) - timedelta(days=14)).isoformat(timespec="seconds"))).fetchall()
    today = datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%d")
    out = []
    for r in rows:
        st = _ping_state(con, r["id"])
        if not st.get("stop") and st.get("last") != today:
            out.append(r)
    return out


def _send_pings(c, con, rows, cfg: dict, stats: dict, errors: list[str], tge) -> None:
    """Один короткий пинг, если рекрутер не ответил ни на что после нашего сообщения."""
    for r in rows:
        ok, why = _can_send(con, cfg)
        if not ok:
            stats["ping_wait"] = why
            break
        user = re.search(r"@(\w+)", r["status_reason"]).group(1)
        sent_at = datetime.fromisoformat(r["applied_at"])
        msgs = c.get_messages(user, limit=30)
        if any(not m.out and m.date >= sent_at for m in msgs):
            kv_set(con, f"dm_ping:{r['id']}", "replied")   # ответил — дальше переписку ведёт _reply_incoming
            continue
        if any(m.out and m.date > sent_at + timedelta(minutes=5) and not (m.message or "").startswith(PING_PREFIXES)
               for m in msgs):
            kv_set(con, f"dm_ping:{r['id']}", "manual")    # владелец дописал сам — не вмешиваемся
            continue
        st = _ping_state(con, r["id"])
        # r["title"] у Telegram — сырая первая строка поста (#город, эмодзи); нормальное название даёт ИИ
        title = (json.loads(r["brain"] or "{}").get("title") or "").split(" (")[0].strip()
        text = PINGS[st.get("n", 0) % len(PINGS)].format(title=f"«{title}»" if title else "из вашего поста")
        try:
            c.send_message(user, text)
        except (tge.PeerFloodError, tge.FloodWaitError) as e:
            kv_set(con, "dm_pause_until", str(time.time() + 86400))
            errors.append(f"Telegram ограничил отправку ({type(e).__name__}): пинги на паузе 24 ч")
            break
        except SKIPPABLE(tge):
            kv_set(con, f"dm_ping:{r['id']}", "failed")
            continue
        now = time.time()
        today = datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%d")
        kv_set(con, f"dm_ping:{r['id']}", json.dumps({"n": st.get("n", 0) + 1, "last": today}))
        kv_set(con, "dm_times", ",".join(str(t) for t in (_sent_times(con) + [now])[-200:]))
        stats["dm_pinged"] = stats.get("dm_pinged", 0) + 1
        time.sleep(random.uniform(20, 60))


# ---------------------------------------------------------------- ответы рекрутерам

def _talk_rows(con) -> list:
    """Наши TG-отклики за 30 дней — в них ищем новые входящие от рекрутера."""
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
    return con.execute(
        "SELECT * FROM vacancies WHERE source='tg' AND status IN ('applied','interview') "
        "AND status_reason LIKE 'написал @% в Telegram' AND applied_at > ?", (since,)).fetchall()


def _reply_incoming(c, con, rows, cfg: dict, stats: dict, errors: list[str]) -> None:
    """Рекрутер ответил — отвечаем сами по профилю, владельцу уведомление.
    Оффер, документы, большое тестовое — только алерт. Последнее слово наше — ничего не делаем."""
    import json
    from . import bot, brain
    from .core import in_work_hours
    ok, why = _can_send(con, cfg)
    if not ok and why == "вне рабочих часов" and not in_work_hours(cfg, "chat_hours_msk"):
        return   # отвечаем рекрутерам в часы ответов HR (9-21 МСК), первые сообщения — в dm_hours
    chats = []
    for r in rows:
        user = re.search(r"@(\w+)", r["status_reason"]).group(1)
        try:
            msgs = list(reversed(c.get_messages(user, limit=15)))
        except Exception:  # noqa: BLE001
            continue
        if not msgs or msgs[-1].out:
            continue
        last = msgs[-1]
        key = f"dm_reply:{user.lower()}:{last.id}"
        if kv_get(con, key):
            continue
        hist = "\n".join(f"{'Я' if m.out else 'Рекрутер'}: {m.message or '[файл]'}" for m in msgs)
        title = (json.loads(r["brain"] or "{}").get("title") or r["title"] or "")[:120]
        chats.append({"chat_id": user, "message_id": last.id, "is_bot": False, "vacancy": title,
                      "company": json.loads(r["brain"] or "{}").get("company") or "", "history": hist[-6000:], "_key": key})
    if not chats:
        return
    try:
        answers = {str(a.get("chat_id")): a for a in brain.answer_chats(
            [{k: v for k, v in ch.items() if k != "_key"} for ch in chats])}
    except Exception as e:  # noqa: BLE001
        errors.append(f"ИИ-ответы рекрутерам TG: {e}")
        return
    for ch in chats:
        a = answers.get(ch["chat_id"]) or {}
        answer = (a.get("answer") or "").strip()
        last_in = ch["history"].rsplit("\n", 1)[-1][-600:]
        if a.get("needs_human"):
            kv_set(con, ch["_key"], "alerted")
            bot.send(f"🙋 <b>Рекрутер @{bot._e(ch['chat_id'])} — нужен ваш ответ</b>: {bot._e(a.get('why') or '')}\n"
                     f"{bot._e(ch['vacancy'])}\n\n<i>{bot._e(last_in)}</i>")
            continue
        if not answer:
            kv_set(con, ch["_key"], "noreply")
            continue
        try:
            c.send_message(ch["chat_id"], answer)
        except Exception as e:  # noqa: BLE001
            errors.append(f"TG ответ @{ch['chat_id']}: {type(e).__name__}")
            continue
        kv_set(con, ch["_key"], now_iso())
        stats["dm_replied"] = stats.get("dm_replied", 0) + 1
        bot.send(f"🤖 <b>Ответил рекрутеру @{bot._e(ch['chat_id'])}</b>: {bot._e(ch['vacancy'])}\n\n"
                 f"<i>{bot._e(last_in)}</i>\n\n➡️ {bot._e(answer[:900])}")
        time.sleep(random.uniform(20, 60))
