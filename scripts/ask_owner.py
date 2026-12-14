"""Спросить владельца через Telegram-бот и дождаться ответа (для Claude, который заполняет формы на сервере).

  python scripts/ask_owner.py "Do you require visa sponsorship?" --form "Acme, Backend Lead" --scope "США"
  python scripts/ask_owner.py "Введите текст с картинки" --photo work/forms/captcha.png --no-save

Ждёт до 9 минут (вызывать с таймаутом Bash 600000 мс). Печатает ответ.
Код выхода: 0 ответ есть, 2 ответа нет (форму отложить), 3 владелец сказал пропустить форму.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aa.core import load_env  # noqa: E402
from aa.apply import owner  # noqa: E402
from aa.i18n import tr  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("question")
    p.add_argument("--form", default="", help=tr("компания и роль, для подписи"))
    p.add_argument("--photo", default="", help=tr("картинка (капча, скриншот поля)"))
    p.add_argument("--scope", default=tr("везде"), help=tr("где действует ответ: везде, страна, тип вакансии"))
    p.add_argument("--no-save", action="store_true", help=tr("не запоминать (капча, разовый вопрос)"))
    p.add_argument("--timeout", type=int, default=540)
    p.add_argument("--answer", default="", help=tr("ответ уже есть (владелец ответил в чате): только записать в answers.md"))
    a = p.parse_args()
    load_env()
    if a.answer:
        owner.remember(a.question, a.answer, a.scope)
        print(a.answer)
        return
    question = a.question
    from aa import geo
    from aa.scoring import salary, salary_dialog
    if salary.SALARY_Q.search(question):   # зарплата: подсказать рыночную вилку по стране из --scope и роли из --form
        cc = sorted(geo.countries_in(a.scope))
        if cc:
            role = a.form.split(",", 1)[-1].strip() if a.form else ""
            question += "\n\n" + salary_dialog.hint_text(salary.form_hint(cc[0], role))
    photo = Path(a.photo).read_bytes() if a.photo else None
    ans = owner.ask(question, a.form, photo, save=not a.no_save, scope=a.scope, timeout=min(a.timeout, 570))
    if ans is None:
        print(tr("НЕТ ОТВЕТА: владелец не ответил, форму отложить (поздний ответ сохранится в answers.md)"))
        sys.exit(2)
    if ans == "SKIP":
        print(tr("ПРОПУСТИТЬ: владелец сказал пропустить эту форму"))
        sys.exit(3)
    print(ans)


if __name__ == "__main__":
    main()
