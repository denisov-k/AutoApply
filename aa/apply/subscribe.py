"""Подписка на рассылки вакансий ботом: с согласия владельца, данного один раз в /setup.

Подобранные площадки (/alerts find, kv alert_suggestions) бот обрабатывает в браузере сервера (Claude + Playwright
MCP, prompts/subscribe_alert.md), не больше PER_TICK за проход watch. Аккаунты, пароли, капча и согласия шире
рассылки вакансий: бот останавливается и сообщает владельцу. Боевой режим выключен ([mode] live = false): форма
заполняется, но не отправляется. Письмо со ссылкой подтверждения от площадки, ожидающей подтверждения, разбирает
inbox (confirm_from_mail): бот открывает ссылку и сообщает результат. Статусы: kv alert_subs, показ в /alerts.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from urllib.parse import urlparse

from aa.core import ROOT, db, kv_get, kv_set, load_config

from aa.texttools import clip
from aa.i18n import N_, tr
from aa import telegram
from aa import llm
from aa.apply import webforms

log = logging.getLogger("aa.apply.subscribe")
PER_TICK = 2
RETRY_DAYS = 7
CONFIRM_RE = re.compile(r"confirm|bevestig|bestätig|verif|activ|aktiv|potwierd|подтверд|activeer|valider", re.I)
LABEL = {"subscribed": N_("✅ подписка оформлена"), "confirm_pending": N_("📨 жду письмо с подтверждением"),
         "confirmed": N_("✅ подписка подтверждена"), "ready": N_("🧪 пробно: форма заполнена, не отправлена"),
         "account": N_("🔑 нужен аккаунт: подпишитесь сами"), "captcha": N_("🧩 капча: подпишитесь сами"),
         "blocked": N_("🛡 сайт не пускает бота: подпишитесь сами"),
         "consent": N_("⚠️ требует согласия шире рассылки: подпишитесь сами"),
         "needs_more": N_("📝 просит больше данных: подпишитесь сами"), "no_form": N_("❔ рассылку на сайте не нашёл"),
         "error": N_("⚠️ ошибка, попробую позже")}
DONE = {"subscribed", "confirmed", "account", "captcha", "blocked", "consent", "needs_more", "no_form"}


def consent(con=None) -> bool:
    return bool(kv_get(con or db(), "alerts_consent", ""))


def set_consent(on: bool, con=None) -> None:
    kv_set(con or db(), "alerts_consent", str(time.time()) if on else "")


def subs(con=None) -> dict:
    try:
        return json.loads(kv_get(con or db(), "alert_subs", "") or "{}")
    except ValueError:
        return {}


def _save(con, data: dict) -> None:
    kv_set(con, "alert_subs", json.dumps(data, ensure_ascii=False))


def base_domain(url_or_host: str) -> str:
    host = (urlparse(url_or_host).hostname if "://" in url_or_host else url_or_host) or ""
    parts = host.lower().removeprefix("www.").split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def pending(con) -> list[dict]:
    """Подобранные площадки, на которые ещё не пробовали подписаться (или ошибка давнее RETRY_DAYS)."""
    data = subs(con)
    out = []
    for x in json.loads(kv_get(con, "alert_suggestions", "") or "[]"):
        st = data.get(base_domain(x.get("url", "")), {})
        if st.get("status") in DONE or st.get("status") == "confirm_pending":
            continue
        if st and time.time() - st.get("at", 0) < RETRY_DAYS * 86400 and st.get("status") != "ready":
            continue
        out.append(x)
    return out


def _name() -> dict:
    """Имя и фамилия латиницей (SMTP_NAME_EN, иначе SMTP_NAME_RU): форма рассылки может их требовать."""
    full = (os.environ.get("SMTP_NAME_EN") or os.environ.get("SMTP_NAME_RU") or "").split()
    return {"first_name": full[0], "last_name": " ".join(full[1:])} if len(full) >= 2 else {}


def _prompt(item: dict, dry: bool, cfg: dict) -> str:
    email = os.environ.get("SMTP_USER") or ""
    queries = (cfg.get("salary", {}).get("queries") or cfg.get("boards", {}).get("adzuna_queries")
               or cfg.get("hh", {}).get("queries") or [])[:3]
    countries = cfg.get("salary", {}).get("countries") or []
    return ((ROOT / "prompts" / "subscribe_alert.md").read_text(encoding="utf-8")
            + "\n\n===== Режим =====\n" + ("ПРОБНЫЙ: форму НЕ отправлять" if dry else "БОЕВОЙ: отправить форму")
            + "\n\n===== Сайт =====\n" + json.dumps({"name": item.get("name"), "url": item.get("url")}, ensure_ascii=False)
            + "\n\n===== Данные =====\n" + json.dumps({"email": email, **_name()}, ensure_ascii=False)
            + "\n\n===== Поиск =====\n" + json.dumps({"queries": queries, "countries": countries}, ensure_ascii=False))


def subscribe_one(item: dict, dry: bool, cfg: dict) -> dict:
    r = llm.run(_prompt(item, dry, cfg), f"subscribe_{base_domain(item.get('url', ''))}", timeout=900,
                mcp_config=webforms.mcp_config(), tools=["mcp__browser__*"], model=webforms.config().get("model"),
                check=False)
    if not r.ok:
        return {"status": "error", "reason": r.error[:200]}
    try:
        res = llm.extract_json(r.text)
    except Exception:  # noqa: BLE001 — ошибка уходит в отчёт подписки
        return {"status": "error", "reason": "нет JSON в ответе"}
    return res if isinstance(res, dict) and res.get("status") in LABEL else {"status": "error", "reason": str(res)[:200]}


def tick(cfg: dict | None = None, limit: int = PER_TICK) -> list[dict]:
    """Из watch и после подбора рассылок: подписаться на следующие площадки (если владелец разрешил)."""
    con = db()
    if not consent(con) or not os.environ.get("SMTP_USER"):
        return []
    lock = webforms.LOCK   # браузер с формами общий: по очереди
    if lock.exists() and time.time() - lock.stat().st_mtime < 3 * 3600:
        return []
    cfg = cfg or load_config()
    dry = not cfg.get("mode", {}).get("live", False)
    todo = pending(con)[:limit]
    if not todo:
        return []
    lock.write_text(str(os.getpid()))
    results = []
    try:
        for item in todo:
            res = subscribe_one(item, dry, cfg)
            data = subs(con)
            dom = base_domain(item.get("url", ""))
            data[dom] = {"status": res["status"], "reason": (res.get("reason") or "")[:300], "at": time.time(),
                         "name": item.get("name"), "url": item.get("url"), "alert": res.get("alert", ""),
                         "sender": base_domain(res.get("sender_hint") or dom)}
            _save(con, data)
            results.append({**res, "name": item.get("name"), "url": item.get("url")})
            telegram.send(tr("📬 Рассылка {p0}: {p1}\n{p2}", p0=telegram.esc(item.get("name") or dom), p1=tr(LABEL[res["status"]]),
                        p2=telegram.esc(clip(res.get("alert") or res.get("reason") or "", 300))))
    finally:
        lock.unlink(missing_ok=True)
    return results


def confirm_from_mail(con, domain: str, subject: str, links: list[tuple[str, str]]) -> bool:
    """Письмо от площадки, где ждём подтверждения: открыть ссылку подтверждения. True, если письмо обработано."""
    import httpx

    data = subs(con)
    key = next((k for k, v in data.items() if v.get("status") == "confirm_pending"
                and (base_domain(domain) in (k, v.get("sender")) or domain.endswith("." + k))), None)
    if not key:
        return False
    link = next((h for t, h in links if CONFIRM_RE.search(t) or CONFIRM_RE.search(h)), None)
    if not link and not CONFIRM_RE.search(subject):
        return False
    ok = False
    if link:
        try:
            r = httpx.get(link, follow_redirects=True, timeout=30, headers={"User-Agent": "Mozilla/5.0 AutoApply"})
            ok = r.status_code < 400
        except httpx.HTTPError as e:
            log.warning("подтверждение %s: %s", key, e)
    data[key].update(status="confirmed" if ok else "confirm_pending", at=time.time())
    _save(con, data)
    name = telegram.esc(data[key].get("name") or key)
    if ok:
        telegram.send(tr("📬 Рассылка {p0}: {p1}", p0=name, p1=tr(LABEL["confirmed"])))
    else:
        telegram.send(tr("📬 Рассылка {p0}: не смог подтвердить сам, откройте ссылку из письма «{p1}».",
                    p0=name, p1=telegram.esc(subject[:120])))
    return True


def status_lines(con) -> list[str]:
    data = subs(con)
    return [tr("• {p0}: {p1}", p0=v.get("name") or k, p1=tr(LABEL.get(v.get("status"), v.get("status", ""))))
            for k, v in sorted(data.items())]
