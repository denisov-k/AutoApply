"""autoapply — точка входа.

  python run.py run [--dry-run] [--only hh,tg,...]   полный цикл: сбор → ИИ → отклики → чаты → отчёт
  python run.py collect [--only ...]                 только сбор (проверка источников)
  python run.py bot                                  бот: кнопки и команды (держать запущенным)
  python run.py stats                                статистика в консоль
"""
from __future__ import annotations

import argparse
import json
import sys

try:  # консоль Windows (cp1251) падает на эмодзи в сводке
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aa.core import db, load_config, load_env, setup_logging  # noqa: E402
from aa.apply.formqueue import forms_list, forms_mark  # noqa: E402
from aa.i18n import tr  # noqa: E402
from aa.pipeline import cmd_run, cmd_watch  # noqa: E402
from aa.report import incidents_text, stats_text  # noqa: E402
from aa.bot import router as bot_router  # noqa: E402
from aa import profiles  # noqa: E402

log = setup_logging()

def main() -> None:
    load_env()
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["run", "collect", "bot", "stats", "watch", "incidents", "forms", "forms-done", "forms-skip", "forms-auto", "contacts", "salary-hint", "salary", "setup",
                                    "letter", "check-queue", "platform-notes", "form-sheet", "worker", "jobs", "funnel"])
    p.add_argument("target", nargs="?", default="")
    p.add_argument("rest", nargs="*", default=[])   # salary-hint: название роли
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--only", default="")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--value", action="store_true", help="salary-hint: только середина рынка")
    args = p.parse_args()
    if args.cmd in ("run", "collect"):
        cmd_run(args)   # цепочки по профилям «в работе» ставит сам (aa/jobs.py)
    elif args.cmd == "funnel":   # воронка откликов: funnel [дней]
        from aa import funnel
        print(funnel.text(int(args.target or funnel.WINDOW_DAYS)))
    elif args.cmd == "worker":   # обработчик очереди задач (в контейнере рядом с ботом)
        from aa import jobs
        jobs.worker()
    elif args.cmd == "jobs":     # что в очереди задач сейчас
        from aa import jobs
        for r in jobs.pending(db()):
            print(r["id"], r["status"], r["kind"], r["profile"], r["chain"] or "", r["created_at"], r["error"] or "")
    elif args.cmd == "watch":
        cmd_watch(args)
    elif args.cmd == "bot":
        bot_router.serve_forever()
    elif args.cmd == "stats":
        print(stats_text(db()))
    elif args.cmd == "incidents":
        print(incidents_text(db()))
    elif args.cmd == "forms":
        print(json.dumps(forms_list(), ensure_ascii=False, indent=1))
    elif args.cmd == "salary-hint":   # salary-hint DE "Team Lead Engineering": рыночная вилка для формы
        from aa.scoring import salary, salary_dialog
        h = salary.hint_or_estimate(args.target or "", " ".join(args.rest or []))
        if args.value:   # для форм: только середина рынка числом; не вышло даже оценить — код выхода 1
            if not h:
                sys.exit(1)
            print(f"{h['median']} {h['currency']} gross per year")
        else:
            print(salary_dialog.hint_text(h))
    elif args.cmd == "contacts":   # для форм в Chrome: те же контакты и ответы владельца, что у серверных форм
        from aa.apply import webforms
        from aa import answers
        print(webforms.contacts_text())
        if args.target:   # contacts v123: только ответы, верные для этой вакансии (страна, компания)
            row = db().execute("SELECT company, location, title FROM vacancies WHERE rowid=?", (args.target.lstrip("v"),)).fetchone()
            print("\n===== answers.md (для этой вакансии) =====\n" + (answers.for_vacancy(row["company"], row["location"], row["title"]) if row else ""))
        else:
            print("\n===== answers.md =====\n" + answers.all_text())
    elif args.cmd in ("forms-done", "forms-skip"):
        print(forms_mark(args.target, args.cmd == "forms-done"))
    elif args.cmd == "letter":   # letter v123: письмо вакансии, для форм без поля под письмо (приложить файлом)
        row = db().execute("SELECT letter FROM vacancies WHERE rowid=?", (args.target.lstrip("v") or "0",)).fetchone()
        if not row or not row["letter"]:
            sys.exit(tr("письма нет"))
        print(row["letter"])
    elif args.cmd == "form-sheet":   # form-sheet v123: лист ответов на поля формы (для Chrome; владельца не спрашивает)
        from aa.apply import formsheet, webforms
        row = db().execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (args.target.lstrip("v") or "0",)).fetchone()
        if not row:
            sys.exit(tr("не найдено"))
        ex = json.loads(row["extra"] or "{}")
        sheet = ex.get("form_sheet")
        if not formsheet.fresh(sheet, ex.get("apply_url") or row["url"]):
            sheet = formsheet.build(row, webforms._uploads(), webforms._letter_file(row))
        if not sheet:
            sys.exit(tr("поля формы не прочитались: заполнять по правилам, как обычно"))
        print(formsheet.as_text(sheet))
    elif args.cmd == "platform-notes":   # platform-notes <url> [--chrome]: особенности площадки формы
        from aa import platforms
        print(platforms.forms_notes(args.target, chrome="chrome" in args.rest) or tr("особенностей этой площадки не записано"))
    elif args.cmd == "check-queue":   # раз в день: снять из очереди вакансии, закрытые у работодателя (все профили в работе)
        from aa import jobs
        jobs.plan_each_profile(db(), "check_queue")
        print(jobs.submit())
    elif args.cmd == "setup":
        # первый запуск: токен бота и владелец; дальше настройка продолжается в боте (/setup)
        from aa.bot import setup_wizard
        setup_wizard.terminal()
    elif args.cmd == "salary":
        # пороги зарплаты: текущие и по рынку; предложение уходит в бот
        from aa.scoring import salary, salary_dialog
        print(salary_dialog.propose(load_config(), force=True))
    elif args.cmd == "forms-auto":
        # формы с сервера (headless): forms-auto [v123] [--dry-run] [--limit N]; без v123 — задачи по профилям в работе
        from aa.apply import webforms
        if args.target:
            dry = args.dry_run or not load_config().get("mode", {}).get("live", False)
            print(json.dumps(webforms.run(dry=dry, limit=args.limit or None, only=args.target), ensure_ascii=False, indent=1))
            from aa import digest
            digest.flush()   # исход этой формы — сразу, не дожидаясь общей сводки
        else:
            from aa import jobs
            if not jobs.pending(db(), ("forms",)):   # прошлые формы ещё в очереди: вторые не ставим
                jobs.plan_each_profile(db(), "forms", {"dry": args.dry_run, "limit": args.limit or None})
            print(jobs.submit())

if __name__ == "__main__":
    main()
