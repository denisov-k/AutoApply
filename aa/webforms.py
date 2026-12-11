"""Отклики через формы на сайтах с сервера: Claude Code + headless Chromium (Playwright MCP).

Берёт вакансии из очереди форм (/forms), по одной запускает `claude -p` с браузером и инструкцией
prompts/server_forms.md. Неизвестные вопросы Claude задаёт владельцу через бот (scripts/ask_owner.py),
ответы копятся в profile/answers.md. Входы на сайты делает browser/site_login.mjs (Claude паролей не видит).
Что сервер сделать не может (капча без картинки, Cloudflare, нет входа), остаётся в очереди для Chrome владельца.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from . import boards, bot, mail
from .core import EMAIL_RE, ROOT, db, load_config, now_iso, set_status

log = logging.getLogger("aa.webforms")
SHOTS = ROOT / "work" / "forms"
UPLOAD = SHOTS / "upload"
LOCK = ROOT / "work" / "forms.lock"
MAX_TRIES = 3
# Сайты, где нужен вход. Хост → имя сайта для browser/site_login.mjs
LOGIN_SITES = {"getmatch.ru": "getmatch", "career.habr.com": "habr", "u.habr.com": "habr"}
AUTO_LOGIN = {"getmatch"}   # входит сам по коду из письма; остальные — владелец через remote_login.mjs
# Финальные статусы: вакансия уходит из очереди сервера
CHROME = {"captcha", "blocked", "login", "no_form"}   # остаётся владельцу (Chrome / вручную)


def _cfg() -> dict:
    return load_config().get("forms", {})


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").removeprefix("www.")


def _extra(r) -> dict:
    return json.loads(r["extra"] or "{}")


def _save_extra(con, vid: str, extra: dict) -> None:
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), vid))
    con.commit()


def _uploads() -> dict[str, str]:
    """Резюме под именами, которые увидит работодатель (имя файла = имя при загрузке)."""
    from .tg_dm import resume_files, resume_for
    UPLOAD.mkdir(parents=True, exist_ok=True)
    out = {}
    for lang in sorted(resume_files()):
        path, name = resume_for(lang)
        if path:
            dst = UPLOAD / name
            if not dst.exists() or dst.stat().st_mtime < path.stat().st_mtime:
                shutil.copy2(path, dst)
            out[lang] = str(dst)
    return out


def _contacts() -> str:
    lines = []
    for k, label in (("SMTP_NAME_EN", "Имя латиницей"), ("SMTP_NAME_RU", "Имя кириллицей")):
        if os.environ.get(k):
            lines.append(f"{label}: {os.environ[k]}")
    mail = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")
    if mail:
        lines.append(f"Почта: {mail}")
    return "\n".join(lines) or "нет (спросить владельца)"


def _site_login(cmd: str, site: str) -> bool:
    try:
        r = subprocess.run(["node", str(ROOT / "browser" / "site_login.mjs"), cmd, site], cwd=ROOT,
                           capture_output=True, text=True, timeout=400)
        log.info("site_login %s %s: %s %s", cmd, site, r.returncode, (r.stdout + r.stderr).strip()[:300])
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log.warning("site_login %s %s: %s", cmd, site, e)
        return False


def _ensure_login(site: str, cache: dict, dry: bool = False) -> bool:
    if site in cache:
        return cache[site]
    ok = _site_login("check", site) or (not dry and site in AUTO_LOGIN and _site_login("login", site))
    cache[site] = ok
    if dry:
        return ok
    if ok:
        bot.alert_clear(f"login_{site}")
    elif site in AUTO_LOGIN:
        bot.alert_once(f"login_{site}", f"🔑 Не получилось войти в {site} с сервера (вход по коду). Формы {site} пока "
                                       "остаются для Chrome. Проверьте почту в .env (scripts/mail_setup.py) или напишите Claude.", hours=24)
    else:
        bot.alert_once(f"login_{site}", f"🔑 Нет входа в {site} в браузере сервера, эти формы остаются для Chrome. "
                                       "Войти: скажите Claude «войди в Хабр на сервере».", hours=72)
    return ok


def _prompt(r, dry: bool, files: dict[str, str]) -> str:
    from . import brain
    from .owner import ANSWERS
    ex = _extra(r)
    answers = ANSWERS.read_text(encoding="utf-8") if ANSWERS.exists() else "(пока пусто)"
    item = {"id": f"v{r['rowid']}", "company": r["company"], "title": r["title"], "url": r["url"],
            "apply_url": ex.get("apply_url") or r["url"], "lang": r["lang"], "location": r["location"],
            "source": r["source"], "letter": r["letter"] or ""}
    return (
        (ROOT / "prompts" / "server_forms.md").read_text(encoding="utf-8")
        + f"\n\n===== Режим =====\n{'ПРОБНЫЙ: форму НЕ отправлять, владельца не спрашивать' if dry else 'БОЕВОЙ: отправить форму'}\n"
        + ("ПРОВЕРКА ЗАПОЛНЕНИЯ: пункт 3 (подходит ли вакансия) пропусти, заполни форму целиком.\n"
           if dry and os.environ.get("AA_FORMS_FORCE") else "")
        + f"\n===== Вакансия =====\n{json.dumps(item, ensure_ascii=False, indent=1)}\n"
        + f"\n===== Описание вакансии (из базы, может быть неполным) =====\n{(r['description'] or '')[:3000]}\n"
        + f"\n===== Контакты =====\n{_contacts()}\n"
        + "\n===== Файлы =====\n" + "".join(f"резюме, язык {k}: {v}\n" for k, v in files.items())
        + f"\n===== answers.md (ответы владельца) =====\n{answers}\n\n{brain._profile()}\n")


def _mcp_config() -> str:
    """Настройки браузера для Claude. Пути /app/ (Docker) заменяются на папку проекта. [forms] headed = true:
    браузер с окном (для домашнего компьютера), [forms] browser = "chrome": установленный Chrome вместо Chromium."""
    cfg = json.loads((ROOT / "browser" / "forms_mcp.json").read_text(encoding="utf-8"))
    srv = cfg["mcpServers"]["browser"]
    root = str(ROOT).replace("\\", "/").rstrip("/") + "/"
    args = [a.replace("/app/", root) if a.startswith("/app/") else a for a in srv["args"]]
    f = _cfg()
    if f.get("headed"):
        out, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif a == "--executable-path":   # headless-shell не умеет окно
                skip = True
            elif a != "--headless":
                out.append(a)
        args = out
    if f.get("browser") and "--browser" in args:
        args[args.index("--browser") + 1] = f["browser"]
    srv["args"] = args
    path = ROOT / "work" / "forms_mcp.json"
    path.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    return str(path)


def _claude(prompt: str, tag: str, timeout: int) -> dict:
    from . import brain
    exe = os.environ.get("AA_CLAUDE_EXE") or shutil.which("claude") or "claude"
    (ROOT / "work" / f"last_prompt_form_{tag}.txt").write_text(prompt, encoding="utf-8")
    cmd = [exe, "-p", "--output-format", "json", "--mcp-config", _mcp_config(),
           "--strict-mcp-config", "--allowedTools", "mcp__browser__*,Bash(python scripts/ask_owner.py:*)"]
    if _cfg().get("model"):
        cmd += ["--model", _cfg()["model"]]
    env = {**os.environ, "BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "600000"}
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                          timeout=timeout, cwd=ROOT, env=env)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = {}
    result = data.get("result", "") if isinstance(data, dict) else ""
    failed = proc.returncode != 0 or data.get("is_error")
    brain._claude_health(bool(failed), f"{proc.stderr} {result if failed else ''}")
    (ROOT / "work" / f"last_answer_form_{tag}.txt").write_text(result or proc.stderr or proc.stdout, encoding="utf-8")
    if failed:
        return {"status": "error", "reason": f"claude: {(proc.stderr or result)[:200]}"}
    try:
        res = brain._extract_json(result)
    except Exception:  # noqa: BLE001
        return {"status": "error", "reason": "в ответе Claude нет JSON"}
    res["cost"] = data.get("total_cost_usd")
    return res if isinstance(res, dict) else {"status": "error", "reason": "ответ не объект"}


def _items(only: str = "") -> list:
    from run import forms_list   # noqa: PLC0415 — общий список очереди форм
    con = db()
    out = []
    if only.startswith("v"):   # одна вакансия по id, даже не из очереди (проверка на конкретной форме)
        r = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (only[1:],)).fetchone()
        return [r] if r else []
    for it in forms_list():
        if it["kind"] != "vacancy" or (only and it["id"] != only):
            continue
        r = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (it["id"][1:],)).fetchone()
        ex = _extra(r)
        if not only and (ex.get("form_route") == "chrome" or ex.get("form_tries", 0) >= MAX_TRIES):
            continue
        out.append(r)
    return out


def _cleanup() -> None:
    """Снимки страниц и логи браузера: день; скриншоты форм: две недели."""
    now = time.time()
    for f in SHOTS.glob("*"):
        if f.is_file():
            keep = 14 * 86400 if f.suffix == ".png" else 86400
            if now - f.stat().st_mtime > keep:
                f.unlink(missing_ok=True)


def _busy() -> bool:
    run_lock = ROOT / "work" / "run.lock"
    return run_lock.exists() and time.time() - run_lock.stat().st_mtime < 3 * 3600


def run(dry: bool = False, limit: int | None = None, only: str = "") -> list[dict]:
    """Пройти очередь форм. Возвращает результаты (для отчёта и проверки)."""
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600:
        log.info("forms: уже идёт")
        return []
    if _busy() and not only:
        log.info("forms: идёт run, пропускаю")
        return []
    LOCK.write_text(str(os.getpid()))
    results: list[dict] = []
    try:
        SHOTS.mkdir(parents=True, exist_ok=True)
        _cleanup()
        files = _uploads()
        logins: dict[str, bool] = {}
        limit = limit or int(_cfg().get("per_run", 5))
        con = db()
        for r in _items(only)[:limit]:
            ex = _extra(r)
            url = ex.get("apply_url") or r["url"]
            plat = ex.get("platform_apply") or boards.platform_of(url)
            if plat:   # отклик внутри площадки: правила запрещают автоматизацию, отправляет владелец
                ex.update(platform_apply=plat, form_route="chrome",
                          form_last={"status": "platform", "reason": plat, "at": now_iso()})
                _save_extra(con, r["id"], ex)
                results.append({"id": f"v{r['rowid']}", "status": "platform", "reason": plat,
                                "company": r["company"], "title": r["title"]})
                continue
            site = LOGIN_SITES.get(_host(url)) or LOGIN_SITES.get(_host(r["url"]))
            if site and not _ensure_login(site, logins, dry):
                results.append({"id": f"v{r['rowid']}", "status": "login", "reason": f"нет входа в {site}",
                                "company": r["company"], "title": r["title"]})
                continue
            t0 = time.time()
            try:
                res = _claude(_prompt(r, dry, files), f"v{r['rowid']}", timeout=int(_cfg().get("timeout", 1500)))
            except subprocess.TimeoutExpired:
                res = {"status": "error", "reason": "не уложился по времени"}
            res.update(id=f"v{r['rowid']}", company=r["company"], title=r["title"], took=int(time.time() - t0))
            results.append(res)
            if not dry:
                _apply(con, r, res)
        if not dry:
            _report(results)
    finally:
        LOCK.unlink(missing_ok=True)
    return results


def _apply(con, r, res: dict) -> None:
    st, reason = res.get("status"), (res.get("reason") or "")[:300]
    ex = _extra(r)
    ex["form_last"] = {"status": st, "reason": reason, "at": now_iso()}
    if res.get("form_url"):
        ex["form_url"] = res["form_url"]
    if st == "submitted":
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "done", "форма отправлена с сервера", applied_at=now_iso())
    elif st == "already":
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "done", "отклик уже был (сайт так показывает)")
    elif st == "email" and EMAIL_RE.fullmatch((res.get("email") or "").strip()) and mail.auto_send(load_config()):
        _save_extra(con, r["id"], ex)
        res["reason"] = mail.queue(con, con.execute("SELECT rowid,* FROM vacancies WHERE id=?", (r["id"],)).fetchone(),
                                   to=res["email"].strip())
    elif st in ("closed", "unsuitable"):
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "skipped", f"форма: {reason or st}")
    elif st in CHROME or st == "email":   # email сюда, если почта не настроена или auto_send выключен
        ex["form_route"] = "chrome"
        _save_extra(con, r["id"], ex)
    else:   # need_owner, error, ready: попробуем ещё
        ex["form_tries"] = ex.get("form_tries", 0) + 1
        if ex["form_tries"] >= MAX_TRIES:
            ex["form_route"] = "chrome"
        _save_extra(con, r["id"], ex)


LABEL = {"platform": "🏢 отклик на площадке, отправьте сами", "submitted": "📨 отправлено", "already": "✔️ отклик уже был", "closed": "🚫 закрыта", "unsuitable": "⏭ не подошла",
         "captcha": "🧩 капча, в Chrome", "blocked": "🛡 защита от ботов, в Chrome", "login": "🔑 нужен вход, в Chrome",
         "no_form": "✉️ без формы, вручную", "email": "📧 по почте", "need_owner": "❓ жду ваш ответ", "error": "⚠️ ошибка"}


def _report(results: list[dict]) -> None:
    for res in results:
        if res.get("status") == "submitted":
            shot = SHOTS / Path(res.get("screenshot") or "").name if res.get("screenshot") else None
            cap = f"📨 <b>Отправил форму</b>: {bot._e(res['title'])} — {bot._e(res['company'])}"
            if shot and shot.is_file():
                bot.send_photo(shot.read_bytes(), cap, html_caption=True)
            else:
                bot.send(cap)
    rest = [r for r in results if r.get("status") != "submitted"]
    if rest:
        bot.send("📝 <b>Формы с сервера</b>\n" + "\n".join(
            f"• {LABEL.get(r.get('status'), r.get('status'))}: {bot._e(r['title'][:60])} — {bot._e(r['company'])}"
            + (f" ({bot._e(r.get('reason', '')[:120])})" if r.get("reason") else "") for r in rest))
