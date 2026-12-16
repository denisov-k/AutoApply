"""Напоминания работодателю в чате hh.

Если мы откликнулись, а работодатель молчит или ответил шаблонно («рассмотрим резюме, свяжемся»,
HR-бот закончил опрос), пишем короткое напоминание: на 3-й и на 7-й день после отклика, всего два.
Стоп: отказ, приглашение, живой ответ по существу (на него отвечает chats()), прошло 14 дней.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone

from aa.core import db, in_work_hours, kv_get, kv_set
from aa import hh

log = logging.getLogger("aa.replies.followups")
MSK = timezone(timedelta(hours=3))
DAYS = 14
MAX_PER_RUN = 40

# Шаблонные ответы работодателя и HR-ботов: на них продолжаем напоминать
STANDARD = re.compile(
    r"рассмотрим|изучим|изучаем|ознаком|свяжемся|вернёмся|вернемся|вернуться|получили ваш|"
    r"передали (их |ваши )?(ответы )?работодател|ии-помощник|работа ии|спасибо за (ответы|отклик|интерес)|"
    r"в течение \d|если ваш опыт|если навыки|если мы не (вышли|связались)|нужно чуть-чуть времени",
    re.I)
# В «шаблонном» ответе есть дело для кандидата (форма, тест, вопрос, ссылка, срок): это живой ответ, не напоминаем
ACTION = re.compile(r"https?://|\?|форм[уыа]|анкет|тест|задани|заполн|пройд|пришлите|отправьте|напишите|созвон|"
                    r"позвон|срок|до \d{1,2}[ .]|telegram|телеграм|@\w{4,}", re.I)
STOP_STATES = ("DISCARD", "INVITATION", "INTERVIEW", "OFFER", "HIRED")

# Дни после отклика, когда отправляется очередное напоминание. Больше двух не шлём: это уже навязчиво.
REMIND_DAYS = (3, 7)
TEXTS = [
    "Здравствуйте! Напомню о своём отклике на вакансию {title}. Если позиция ещё открыта, буду рад обсудить.",
    "Добрый день! Хотел уточнить, актуальна ли ещё вакансия {title}. Если нужно что-то рассказать подробнее, напишите, отвечу здесь.",
]


def _today() -> str:
    return datetime.now(MSK).strftime("%Y-%m-%d")


def _msk_date(iso: str) -> str:
    """Дата отклика по Москве, как и «сегодня»: applied_at хранится в UTC, после 21:00 UTC это уже завтра."""
    try:
        d = datetime.fromisoformat(iso)
    except ValueError:
        return iso[:10]
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(MSK).strftime("%Y-%m-%d")


def _applied_at(con, vacancy_id) -> str | None:
    r = con.execute("SELECT applied_at FROM vacancies WHERE id=?", (f"hh:{vacancy_id}",)).fetchone()
    return r[0] if r and r[0] else None


def run_hh(cfg: dict, stats: dict, errors: list[str], t, dry: bool) -> None:
    # пишем работодателю в часы переписки с HR, а не в часы откликов (их можно снять до 0-24)
    if dry or not cfg.get("followups", {}).get("enabled", True) or not in_work_hours(cfg, "chat_hours_msk"):
        return
    # 23.11: веб-чаты hh отвечают 403, поэтому работаем через API переговоров (/negotiations).
    con = db()
    today = _today()
    now = datetime.now(timezone.utc)
    sent = 0
    for n in hh.negotiations(t):
        state = ((n.get("state") or {}).get("id") or "").upper()
        if any(s in state for s in STOP_STATES):
            continue
        vac = n.get("vacancy") or {}
        applied = _applied_at(con, vac.get("id"))
        if not applied:
            continue   # отклик не из autoapply (старые ручные): не трогаем
        key = f"fu:n{n['id']}"
        if con.execute("SELECT 1 FROM chat_replies WHERE chat_id=? AND status IN ('alerted','pending')",
                       (f"n{n['id']}",)).fetchone():
            continue   # ответ работодателя ждёт владельца в очереди: напоминать работодателю нелепо
        st = json.loads(kv_get(con, key) or "{}")
        if st.get("stop") or st.get("last") == today:
            continue
        start = st.get("start") or _msk_date(applied)
        age = datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")
        if age > timedelta(days=DAYS):
            continue
        n_sent = st.get("n", 0)
        if n_sent >= len(REMIND_DAYS) or age < timedelta(days=REMIND_DAYS[n_sent]):
            continue   # ещё рано для следующего напоминания или оба уже отправлены
        try:
            ms = t.api_client.get(f"/negotiations/{n['id']}/messages").get("items") or []
        except Exception as e:  # noqa: BLE001
            log.warning("followup read %s: %s", n["id"], e)
            continue
        if not ms:
            continue
        ms.sort(key=lambda m: m.get("created_at") or "")
        last = ms[-1]
        mine = (last.get("author") or {}).get("participant_type") == "applicant"
        text = last.get("text") or ""
        if not (mine or (STANDARD.search(text) and not ACTION.search(text))):
            continue   # живой ответ по существу: на него отвечает chats(), напоминание не нужно
        try:
            last_at = datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", last.get("created_at") or ""))
            if now - last_at < timedelta(hours=20):
                continue   # не чаще раза в сутки и не в день отклика
        except ValueError:
            pass
        title = (vac.get("name") or "").strip() or "вашу вакансию"
        msg = TEXTS[min(n_sent, len(TEXTS) - 1)].format(title=title)
        try:
            hh.send_chat(t, f"n{n['id']}", msg)
        except Exception as e:  # noqa: BLE001
            err = str(e)
            if "no_invitation" in err or "not_allowed" in err or "forbidden" in err.lower():
                st.update(start=start, stop="chat_closed")   # работодатель не даёт писать до приглашения
                kv_set(con, key, json.dumps(st))
                continue
            log.warning("followup %s: %s", n["id"], e)
            if "captcha" in err.lower() or "капч" in err.lower():
                errors.append("hh: напоминания остановлены капчей")
                break
            continue
        st.update(start=start, last=today, n=st.get("n", 0) + 1)
        kv_set(con, key, json.dumps(st))
        sent += 1
        time.sleep(random.uniform(15, 35))
        if sent >= MAX_PER_RUN:
            break
    stats["followups_hh"] = stats.get("followups_hh", 0) + sent
    if sent:
        log.info("followups hh: %s", sent)
