"""Зарплата: разговор с владельцем в боте. Предложить пороги по рынку и принять ответ, кнопки, ключ Adzuna, плановая проверка раз в месяц (tick). Расчёты — aa/scoring/salary.py."""
from __future__ import annotations

import json
import logging
import re
import time
from aa.core import db, kv_get, kv_set
from aa.i18n import tr
from aa import telegram
from aa.scoring.salary import ADZUNA_KEY, AUTO_APPLY_DAYS, EVERY_DAYS, MIN_HINT, MIN_SAMPLE, apply_floors, saved_floors, snapshots, floors, market, snapshot, targets

log = logging.getLogger("aa.salary")


def _fmt(x) -> str:
    return f"{int(x):,}".replace(",", " ") + " ₽" if x else "—"


def _lines(fl: dict, m: dict | None = None) -> str:
    out = []
    for mk, f in fl.items():
        line = tr("{p0}: от {p1}, руководящим от {p2}", p0=mk, p1=_fmt(f.get('base')), p2=_fmt(f.get('strong')))
        if m and mk in m:
            x = m[mk]
            line += (tr("\n   обычно платят {p0}", p0=_fmt(x['median']))
                     + (tr(", руководящим {p0}", p0=_fmt(x['median_strong'])) if x.get("median_strong") else "")
                     + tr(" · вилок {p0}, руководящих {p1}, {p2}", p0=x['n'], p1=x['n_strong'], p2=x.get('src') or 'вакансии из поиска'))
        out.append(line)
    return "\n".join(out)


def remind_key(countries: list[str]) -> None:
    """Попросить ключ Adzuna, не чаще раза в неделю."""
    con = db()
    if time.time() - float(kv_get(con, "salary_key_asked", "0") or 0) < 7 * 86400:
        return
    kv_set(con, "salary_key_asked", str(time.time()))
    ask_key(countries)


def ask_key(countries: list[str]) -> None:
    con = db()
    telegram.expect(con, "k:" + ",".join(countries))
    head = (tr("🔑 Вакансии и зарплаты по {p0} берутся из Adzuna, нужен ключ.", p0=', '.join(countries)) if countries
            else tr("🔑 Для вакансий и зарплат за рубежом нужен ключ Adzuna."))
    telegram.send(head + "\n" + tr("Adzuna платный: после регистрации 25 тестовых запросов, дальше подписка с картой (цены видны в кабинете после ввода карты). Один сбор по стране тратит 1-2 запроса на каждый поисковый запрос.\n1. Зарегистрируйтесь на developer.adzuna.com и подтвердите почту.\n2. В Dashboard → API Access Details скопируйте Application ID и Application Key.\n3. Пришлите их сюда одним сообщением через пробел: «app_id app_key».\nКлюч сохраню на сервере в secrets/, а сообщение с ним удалю из чата. Отказаться: /salary без стран (порог по этим странам будет из config.toml)."))


def on_key(text: str) -> str:
    """Ответ владельца с ключом Adzuna. Проверяет ключ запросом и сохраняет."""
    import httpx
    parts = text.split()
    if len(parts) != 2:
        return tr("Нужно два значения через пробел: «app_id app_key». Пришлите ещё раз или /salary, чтобы отказаться.")
    r = httpx.get("https://api.adzuna.com/v1/api/jobs/gb/search/1",
                  params={"app_id": parts[0], "app_key": parts[1], "results_per_page": 1}, timeout=30)
    if r.status_code != 200:
        return tr("Adzuna не принял ключ (ответ {p0}). Проверьте и пришлите ещё раз.", p0=r.status_code)
    ADZUNA_KEY.write_text(json.dumps({"app_id": parts[0], "app_key": parts[1]}))
    ADZUNA_KEY.chmod(0o600)
    return ""


def set_countries(cfg: dict, countries: list[str]) -> None:
    """Сохранить страны, собрать по ним вакансии и прислать предложение. Идёт в фоне (из бота)."""
    con = db()
    kv_set(con, "salary_countries", json.dumps(countries))
    notes, need_key = [], []
    for c in countries:
        try:
            note = snapshot(cfg, c, con)
        except Exception as e:  # noqa: BLE001 — ошибка уходит владельцу в ответе
            note = tr("{p0}: не удалось собрать вакансии ({p1})", p0=c, p1=e)
        if note == "need_key":
            need_key.append(c)
        elif note:
            notes.append(note)
    asked = set(json.loads(kv_get(con, "salary_asked", "") or "[]"))
    kv_set(con, "salary_asked", json.dumps(sorted(asked | (set(countries) - set(need_key)))))
    text = propose(cfg, con, force=True, only=[c for c in countries if c not in need_key])
    if notes or not kv_get(con, "salary_pending"):
        telegram.send("\n".join(notes) + ("\n\n" + text if not kv_get(con, "salary_pending") else ""))
    if need_key:
        ask_key(need_key)


def tick(cfg: dict) -> None:
    """Из run: предложить пороги, как только есть данные, для новой страны и раз в 30 дней; через 3 дня без ответа применить."""
    con = db()
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if pend and time.time() - pend.get("at", 0) > AUTO_APPLY_DAYS * 86400:
        apply_floors(con, pend["floors"])
        telegram.send(tr("💰 Ответа не было, поставил пороги зарплаты по рынку:\n") + _lines(pend["floors"]) + tr("\nИзменить: /salary"))
        return
    if pend or time.time() - float(kv_get(con, "salary_checked_at", "0") or 0) < 86400:
        return
    kv_set(con, "salary_checked_at", str(time.time()))   # проверка раз в день
    snaps, need_key = snapshots(con), []
    for c in targets(cfg, con):   # страны поиска: собрать вакансии сразу и потом раз в 30 дней
        if time.time() - (snaps.get(c) or {}).get("at", 0) > EVERY_DAYS * 86400:
            try:
                if snapshot(cfg, c, con) == "need_key":
                    need_key.append(c)
            except Exception as e:  # noqa: BLE001
                log.warning("salary snapshot %s: %s", c, e)
    if need_key:
        remind_key(need_key)
    m = market(cfg, con)
    if not m:
        return   # данных пока мало: проверим завтра
    asked = set(json.loads(kv_get(con, "salary_asked", "") or "[]"))   # страны, о которых уже спрашивали
    if set(m) - asked or time.time() - float(kv_get(con, "salary_proposed_at", "0") or 0) > EVERY_DAYS * 86400:
        kv_set(con, "salary_asked", json.dumps(sorted(asked | set(m))))
        kv_set(con, "salary_proposed_at", str(time.time()))
        propose(cfg, con)


def propose(cfg: dict, con=None, force: bool = False, only: list[str] | None = None) -> str:
    """Посчитать пороги по рынкам и прислать предложение в бот. Возвращает текст (для /salary)."""
    con = con or db()
    m = market(cfg, con)
    if only is not None:
        m = {k: v for k, v in m.items() if k in only}
    s = cfg.get("salary", {})
    default = (tr("Остальные страны: от {p0}, руководящим от {p1} (config.toml).", p0=_fmt(s.get('min_rub')), p1=_fmt(s.get('min_rub_strong_role'))))
    if not m:
        cur = saved_floors(con)
        return ("💰 " + (_lines(cur) + "\n" if cur else "") + default
                + tr("\nДля подбора по рынку мало вакансий с вилкой: нужно от {p0} по одной стране.", p0=MIN_SAMPLE))
    new, now, changed = {}, {}, False
    for mk, x in m.items():
        cb, cs = floors(cfg, mk, con)
        now[mk] = {"base": cb, "strong": cs}
        base = x["base"] or cb
        new[mk] = {"base": base, "strong": max(x["strong"] or cs, base)}
        changed |= abs(base - cb) / max(cb, 1) >= 0.1 or abs(new[mk]["strong"] - cs) / max(cs, 1) >= 0.1
    if not force and not changed:
        return tr("💰 Пороги совпадают с рынком:\n") + _lines(new)
    kv_set(con, "salary_pending", json.dumps({"floors": new, "at": time.time()}))
    text = (tr("💰 <b>Пороги зарплаты по рынку</b>, ₽ в месяц, верх вилки\nПорог: нижняя четверть вилок вашей профессии, отдельно по странам.\n\nСейчас:\n") + _lines(now) + tr("\n\nПо рынку:\n") + _lines(new, m) + tr("\n\n{p0}\n\nПоставить по рынку? Или пришлите свои цифры, по строке на страну: «RU 250000 / 300000».\nБез ответа через {p1} дня поставлю цифры по рынку.", p0=default, p1=AUTO_APPLY_DAYS))
    telegram.send(text, [[(tr("✅ Поставить"), "s:apply:"), (tr("Оставить как есть"), "s:keep:"), (tr("✏️ Свои цифры"), "s:edit:")]])
    return text


def on_button(con, action: str) -> str:
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if action == "apply" and pend:
        apply_floors(con, pend["floors"])
        return tr("✅ пороги поставлены")
    if action == "keep":
        kv_set(con, "salary_pending", "")
        return tr("оставил как есть")
    if action == "edit":
        telegram.expect(con, "s:")
        return tr("✏️ пришлите цифры по строке на страну: «RU 250000 / 300000»")
    return tr("предложение уже не действует")


def on_text(con, text: str) -> str:
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}").get("floors") or {}
    main = next(iter(pend), "RU")
    new = {}
    for line in text.splitlines():
        mk = re.match(r"\s*([A-Za-z]{2})\b", line)
        nums = [int(x.replace(" ", "")) for x in re.findall(r"\d[\d ]{2,}\d", line)]
        if nums:
            new[(mk.group(1) if mk else main).upper()] = {"base": nums[0], "strong": max(nums[-1], nums[0])}
    if not new:
        return tr("Не нашёл цифр. Пример: «RU 250000 / 300000», по строке на страну.")
    apply_floors(con, new)
    return tr("💰 Пороги:\n") + _lines(new)


def hint_text(h: dict | None) -> str:
    if not h:
        return tr("По рынку данных мало: похожих вакансий с указанной зарплатой в базе меньше {p0}.", p0=MIN_HINT)
    if h.get("estimate"):
        f = lambda v: f"{v:,}".replace(",", " ")   # noqa: E731
        return tr("Оценка рынка ({p0}, вакансий с вилкой в базе мало): середина {p1} {p2} брутто в год, обычно {p3}–{p4}.",
                  p0=h["region"], p1=f(h["median"]), p2=h["currency"], p3=f(h["low"]), p4=f(h["high"]))
    ex = "; ".join(f"{t[:40]} ({c[:20]}): {lo:,}–{hi:,}".replace(",", " ") for t, c, lo, hi in h["examples"])
    f = lambda v: f"{v:,}".replace(",", " ")   # noqa: E731
    return tr("По рынку ({p0}): середина {p1} {p2} брутто в год, обычно {p3}–{p4} (по {p5} похожим вакансиям с указанной "
              "зарплатой). Примеры: {p6}", p0=h["region"], p1=f(h["median"]), p2=h["currency"], p3=f(h["low"]),
              p4=f(h["high"]), p5=h["n"], p6=ex)
