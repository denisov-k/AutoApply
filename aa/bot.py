"""Telegram-бот: отчёты, очередь на подтверждение, кнопки, правка текста, команды /run /stats."""
from __future__ import annotations

import html
import json
import logging
import os
import subprocess
import sys
import time

import httpx

from .core import ROOT, db, kv_get, kv_set, load_config, load_env, now_iso, set_env, set_status

log = logging.getLogger("aa.bot")


def _api(method: str, **params):
    token = os.environ["TG_BOT_TOKEN"]
    r = httpx.post(f"https://api.telegram.org/bot{token}/{method}", json=params, timeout=70)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"telegram {method}: {data}")
    return data["result"]


def chat_id() -> str | None:
    return os.environ.get("TG_CHAT_ID") or None


def send(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
    cid = chat_id()
    if not cid:
        log.warning("TG_CHAT_ID не задан — напишите боту /start")
        return None
    params = {"chat_id": cid, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
    try:
        return _api("sendMessage", **params)["message_id"]
    except Exception as e:  # noqa: BLE001
        log.error("send: %s", e)
        return None


def send_photo(data: bytes, caption: str = "") -> None:
    token, cid = os.environ["TG_BOT_TOKEN"], chat_id()
    if not cid:
        return
    try:
        httpx.post(f"https://api.telegram.org/bot{token}/sendPhoto", data={"chat_id": cid, "caption": caption[:1000]},
                   files={"photo": ("captcha.png", data)}, timeout=60)
    except Exception as e:  # noqa: BLE001
        log.error("send_photo: %s", e)


def _e(s) -> str:
    return html.escape(str(s or ""))


SOURCE_NAMES = {"hh": "hh.ru", "tg": "Telegram", "linkedin": "LinkedIn", "remotive": "Remotive",
                "remoteok": "RemoteOK", "wwr": "WeWorkRemotely", "himalayas": "Himalayas", "habr": "Хабр Карьера"}


def vacancy_card(row) -> tuple[str, list]:
    b = json.loads(row["brain"] or "{}")
    sal = b.get("salary_text") or ""
    lines = [
        f"<b>{_e(b.get('title') or row['title'])}</b>",
        f"{_e(b.get('company') or row['company'])} · {SOURCE_NAMES.get(row['source'], row['source'])} · score {row['score']}",
    ]
    if sal:
        lines.append(f"💰 {_e(sal)}")
    lines.append(f"🧭 {_e(b.get('reason'))}")
    if b.get("uncovered"):
        lines.append(f"⚠️ не покрыто: {_e(', '.join(b['uncovered'][:4]))}")
    if row["status_reason"]:
        lines.append(f"ℹ️ {_e(row['status_reason'])}")
    contact = b.get("contact") or row["contact"]
    if contact:
        lines.append(f"✉️ кому: {_e(contact)}")
    lines.append(f"🔗 {_e(row['url'])}")
    lines.append(f"\n<pre>{_e(row['letter'])}</pre>")
    rid = row["rowid"]
    if row["source"] == "hh":
        buttons = [[("✅ Откликнуться", f"v:send:{rid}"), ("✏️ Править", f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    else:
        buttons = [[("✅ Отправил", f"v:done:{rid}"), ("✏️ Править", f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    return "\n".join(lines), buttons


def chat_card(row) -> tuple[str, list]:
    text = (f"💬 <b>Чат hh: {_e(row['vacancy'])}</b>\n{_e(row['question'])[-1500:]}\n\n"
            f"Черновик ответа:\n<pre>{_e(row['answer'])}</pre>")
    key = f"{row['chat_id']}:{row['message_id']}"
    return text, [[("✅ Отправить", f"c:send:{key}"), ("✏️ Править", f"c:edit:{key}"), ("⏭", f"c:skip:{key}")]]


# ------------------------------------------------------------------ обработка нажатий

def _handle_callback(cb: dict) -> None:
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    con = db()
    kind, action, key = (data.split(":", 2) + ["", ""])[:3]
    note = ""
    if kind == "v":
        row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone()
        if not row:
            note = "не найдено"
        elif action == "skip":
            set_status(con, row["id"], "skipped", "пропущено вручную")
            note = "⏭ пропущено"
        elif action == "done":
            set_status(con, row["id"], "done", "отправлено вручную", applied_at=now_iso())
            note = "✅ отмечено как отправленное"
        elif action == "edit":
            kv_set(con, "await_edit", f"v:{key}")
            note = "✏️ пришлите новый текст письма следующим сообщением"
        elif action == "send":
            from . import hh
            t = hh.tool()
            resumes = hh.resume_map(t, load_config())
            res = hh.apply(t, row["id"].split(":", 1)[1], resumes.get(row["resume_variant"] or "B"), row["letter"] or "")
            if res == "ok":
                set_status(con, row["id"], "applied", "отклик по кнопке", applied_at=now_iso())
                note = "✅ отклик отправлен"
            elif res == "test":
                note = "🧪 у вакансии тест — откликнитесь по ссылке вручную"
            else:
                note = f"❌ {res}"
    elif kind == "c":
        chat_s, msg_s = key.split(":")
        row = con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?", (chat_s, msg_s)).fetchone()
        if not row:
            note = "не найдено"
        elif action == "skip":
            con.execute("UPDATE chat_replies SET status='skipped' WHERE chat_id=? AND message_id=?", (chat_s, msg_s))
            con.commit()
            note = "⏭ пропущено"
        elif action == "edit":
            kv_set(con, "await_edit", f"c:{key}")
            note = "✏️ пришлите новый текст ответа следующим сообщением"
        elif action == "draft":
            from . import brain
            vac, _, comp = (row["vacancy"] or "").partition(" — ")
            res = brain.answer_chats([{"chat_id": int(chat_s), "message_id": int(msg_s), "is_bot": False,
                                       "vacancy": vac, "company": comp, "history": row["question"]}])
            answer = ((res or [{}])[0].get("answer") or "").strip()
            con.execute("UPDATE chat_replies SET answer=?, status='pending' WHERE chat_id=? AND message_id=?", (answer, chat_s, msg_s))
            con.commit()
            row = con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?", (chat_s, msg_s)).fetchone()
            body, buttons = chat_card(row)
            send(body, buttons)
            note = "✍️ черновик готов"
        elif action == "send":
            from . import hh
            hh.send_chat(hh.tool(), chat_s if str(chat_s).startswith("n") else int(chat_s), row["answer"])
            con.execute("UPDATE chat_replies SET status='sent' WHERE chat_id=? AND message_id=?", (chat_s, msg_s))
            con.commit()
            note = "✅ ответ отправлен в чат hh"
    try:
        _api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190])
        if note and msg and not note.startswith("✏️"):
            _api("editMessageReplyMarkup", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                 reply_markup={"inline_keyboard": [[{"text": note[:60], "callback_data": "noop"}]]})
    except Exception as e:  # noqa: BLE001
        log.warning("callback reply: %s", e)


def _handle_text(m: dict) -> None:
    text = (m.get("text") or "").strip()
    con = db()
    if text.startswith("/run"):
        subprocess.Popen([sys.executable, str(ROOT / "run.py"), "run"], cwd=ROOT,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        send("🚀 Запускаю поиск и отклики. Отчёт придёт по завершении.")
        return
    if text.startswith("/manual"):
        rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='tg' ORDER BY score DESC LIMIT 30").fetchall()
        if not rows:
            send("Список пуст.")
            return
        lines = ["🌍 <b>LinkedIn / борды — откликнуться вручную</b> (письма: в базе, по ссылке /letter_N)"]
        for r in rows:
            lines.append(f"• {r['score']} · <a href=\"{_e(r['url'])}\">{_e(r['title'][:70])}</a> — {_e(r['company'])} · /letter_{r['rowid']}")
        send("\n".join(lines))
        return
    if text.startswith("/letter_"):
        rid = text.split("_", 1)[1].split("@")[0]
        row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (rid,)).fetchone()
        if row:
            body, buttons = vacancy_card(row)
            send(body, buttons)
        return
    if text.startswith("/claude") or text.startswith("/new"):
        task = text.split(maxsplit=1)[1] if " " in text else ""
        new = text.startswith("/claude_new") or text.startswith("/new")
        if not task:
            send("Напишите задачу: <code>/claude обнови список каналов</code>. Новый разговор — /claude_new &lt;задача&gt;.")
            return
        _start_claude(task, new)
        return
    if text.startswith("/stats"):
        from .report import stats_text
        send(stats_text(con))
        return
    if text.startswith("/start"):
        send("Бот autoapply подключён. Сюда приходят только сводки и вакансии из Telegram. Команды: /run, /stats, /manual. Любое обычное сообщение уходит Claude на сервере (разговор продолжается), /new <задача> начинает новый разговор.")
        return
    if kv_get(con, "await_captcha") == "1" and text and not text.startswith("/"):
        kv_set(con, "await_captcha", "")
        kv_set(con, "captcha_answer", text)
        send("Принял, отправляю капчу.")
        return
    pending = kv_get(con, "await_edit")
    if pending:
        kv_set(con, "await_edit", "")
        kind, key = pending.split(":", 1)
        if kind == "v":
            con.execute("UPDATE vacancies SET letter=? WHERE rowid=?", (text, key))
            con.commit()
            row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone()
            body, buttons = vacancy_card(row)
        else:
            chat_s, msg_s = key.split(":")
            con.execute("UPDATE chat_replies SET answer=? WHERE chat_id=? AND message_id=?", (text, chat_s, msg_s))
            con.commit()
            row = con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?", (chat_s, msg_s)).fetchone()
            body, buttons = chat_card(row)
        send("Текст обновлён:\n\n" + body, buttons)
        return
    if text and not text.startswith("/"):
        # обычное сообщение = задача для Claude на сервере (продолжаем текущий разговор)
        _start_claude(text, False)


_CLAUDE_LOCK = None


def _start_claude(task: str, new: bool) -> None:
    import threading
    global _CLAUDE_LOCK
    if _CLAUDE_LOCK is None:
        _CLAUDE_LOCK = threading.Lock()
    busy = _CLAUDE_LOCK.locked()
    threading.Thread(target=_claude_locked, args=(task, new), daemon=True).start()
    send("⏳ Claude занят прошлой задачей, эта следующая в очереди." if busy else "🧠 Взял, думаю...")


def _claude_locked(task: str, new: bool) -> None:
    with _CLAUDE_LOCK:
        _claude_task(task, new)


def _claude_task(task: str, new: bool) -> None:
    """/claude <задача>: Claude Code в папке проекта, разговор продолжается (--continue), пока не /claude_new.
    Права — AA_CLAUDE_TOOLS из .env (на сервере полный набор, на ноутбуке по умолчанию только чтение)."""
    import shutil
    exe = shutil.which("claude") or shutil.which("claude.cmd") or "/usr/bin/claude"
    tools = os.environ.get("AA_CLAUDE_TOOLS", "Read Grep Glob").split()
    cmd = [exe, "-p", "--output-format", "json", "--allowedTools", *tools]
    if not new:
        cmd.insert(2, "--continue")
    try:
        proc = subprocess.run(cmd, input=task, capture_output=True, text=True, encoding="utf-8",
                              cwd=ROOT, timeout=60 * 60)
        try:
            out = json.loads(proc.stdout).get("result") or proc.stdout
        except json.JSONDecodeError:
            out = proc.stdout or proc.stderr
    except Exception as e:  # noqa: BLE001
        out = f"ошибка: {e}"
    out = out.strip() or "(пустой ответ)"
    for i in range(0, min(len(out), 16000), 3900):
        send(_e(out[i:i + 3900]))


def process_updates(timeout: int = 0) -> int:
    """Забирает накопившиеся нажатия/сообщения. timeout>0 — long polling."""
    con = db()
    offset = int(kv_get(con, "tg_offset", "0") or 0)
    updates = _api("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"])
    for u in updates:
        kv_set(con, "tg_offset", str(u["update_id"] + 1))
        m = u.get("message")
        cb = u.get("callback_query")
        sender = str(((m or cb or {}).get("from") or {}).get("id", ""))
        if not chat_id() and m and (m.get("text") or "").startswith("/start"):
            set_env("TG_CHAT_ID", str(m["chat"]["id"]))
            log.info("TG_CHAT_ID сохранён: %s", m["chat"]["id"])
        if sender != chat_id():
            continue  # чужие сообщения игнорируем
        try:
            if cb:
                _handle_callback(cb)
            elif m:
                _handle_text(m)
        except Exception as e:  # noqa: BLE001
            log.exception("update: %s", e)
            send(f"❌ ошибка обработки: {_e(e)}")
    return len(updates)


def serve_forever() -> None:
    load_env()
    log.info("бот запущен")
    while True:
        try:
            process_updates(timeout=50)
        except Exception as e:  # noqa: BLE001
            log.warning("polling: %s", e)
            time.sleep(10)
