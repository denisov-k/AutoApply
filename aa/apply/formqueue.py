"""Очередь форм для браузера владельца (Claude in Chrome): отклики через сайты и анкеты от HR.

run.py forms / forms-done / forms-skip; prompts/chrome_forms.md. Анкеты по ссылкам от HR копятся в
work/forms_queue.json (queue_form).
"""
from __future__ import annotations

import json

from aa.core import ROOT, db, now_iso, set_status
from aa.apply import owner
from aa.apply.route import apply_route
from aa.i18n import tr
from aa import telegram
from aa import platforms

FORMS_QUEUE = ROOT / "work" / "forms_queue.json"


def forms_list() -> list[dict]:
    """Всё, что заполняется в браузере владельца: отклики через сайты и анкеты от HR."""
    con = db()
    owner.apply_form_skips(con)
    items = []
    for r in con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh' ORDER BY score DESC").fetchall():
        if apply_route(r) != "form":  # Telegram-вакансии попадают сюда, только если в посте есть ссылка на отклик
            continue
        extra = json.loads(r["extra"] or "{}")
        items.append({"id": f"v{r['rowid']}", "kind": "vacancy", "source": r["source"], "score": r["score"],
                      "company": r["company"], "title": r["title"], "url": r["url"],
                      "apply_url": extra.get("apply_url") or r["url"],
                      # ссылка из письма «завершите отклик»: открыть её, а не форму с начала
                      "confirm_url": extra.get("confirm_url") or "", "lang": r["lang"], "letter": r["letter"] or "",
                      "thin": bool(extra.get("thin")),
                      # особенности карьерной системы формы (aa/platforms); пусто — площадка неизвестна
                      "form_notes": platforms.forms_notes(extra.get("apply_url") or r["url"], chrome=True),
                      # отклик внутри площадки (Indeed, LinkedIn...): не заполнять, владелец отправляет сам
                      "platform_apply": extra.get("platform_apply") or "",
                      # server: форму ещё пробует отправить сервер (forms-auto); Chrome берёт только server=false
                      "server": extra.get("form_route") != "chrome" and extra.get("form_tries", 0) < 3,
                      # последняя попытка сервера; unclear: Submit нажат, подтверждения не видно — не отправлять снова
                      "last": (extra.get("form_last") or {}).get("status", "")})
    if FORMS_QUEUE.exists():
        for i, q in enumerate(json.loads(FORMS_QUEUE.read_text(encoding="utf-8"))):
            if not q.get("done"):
                items.append({"id": f"hr{i}", "kind": "hr_form", "title": q.get("title"), "url": q.get("url"),
                              "apply_url": q.get("url"), "letter": ""})
    return items


def reopen_confirm(con, vid: str, link: str) -> bool:
    """Письмо «завершите отклик по ссылке»: вакансия снова в очереди форм, первой открывается ссылка из письма.
    Второе такое письмо по той же вакансии значит, что сервер не справился: форма уходит в Chrome. True — второе."""
    r = con.execute("SELECT status, extra FROM vacancies WHERE id=?", (vid,)).fetchone()
    extra = json.loads((r and r["extra"]) or "{}")
    if not (r and r["status"] == "queued" and extra.get("confirm_url")):   # повторное напоминание до попытки — не в счёт
        extra["confirm_n"] = extra.get("confirm_n", 0) + 1
    extra["confirm_url"] = link
    again = extra.get("confirm_n", 1) > 1
    extra.pop("form_tries", None)
    if again:
        extra["form_route"] = "chrome"
    else:
        extra.pop("form_route", None)
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), vid))
    set_status(con, vid, "queued", "отклик не завершён: сайт ждёт перехода по ссылке из письма")
    return again


def forms_mark(item_id: str, done: bool) -> str:
    if item_id.startswith("v"):
        con = db()
        row = con.execute("SELECT id FROM vacancies WHERE rowid=?", (item_id[1:],)).fetchone()
        if not row:
            return tr("не найдено")
        if done:
            set_status(con, row["id"], "done", "форма отправлена из Chrome", applied_at=now_iso())
        else:
            set_status(con, row["id"], "skipped", "форма пропущена")
        return "ok"
    if item_id.startswith("hr") and FORMS_QUEUE.exists():
        q = json.loads(FORMS_QUEUE.read_text(encoding="utf-8"))
        i = int(item_id[2:])
        if 0 <= i < len(q):
            q[i]["done"] = True
            q[i]["result"] = "sent" if done else "skipped"
            FORMS_QUEUE.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
            return "ok"
    return tr("не найдено")


def queue_form(url: str, title: str) -> None:
    """Анкеты по ссылкам от HR — в очередь Chrome-пачки (work/forms_queue.json)."""
    p = FORMS_QUEUE
    q = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    if not any(x["url"] == url for x in q):
        q.append({"url": url, "title": title, "at": now_iso(), "done": False})
        p.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
        telegram.send(tr("📝 HR прислал анкету: {p0}\nДобавил в очередь на заполнение в Chrome, список по /forms.", p0=telegram.esc(title)))
