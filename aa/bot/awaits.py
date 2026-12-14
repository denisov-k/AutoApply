"""Ответы владельца текстом на вопросы бота (ожидания): мастер и анкеты, ключ Adzuna, правка ответов анкеты HR, зарплата, письмо, ответы работодателям."""
from __future__ import annotations

import re
import threading
from aa.core import kv_set, load_config
from aa.i18n import tr
from aa.apply.cards import chat_card, vacancy_card
from aa import telegram
from aa.bot import setup_wizard
from aa.scoring import salary_dialog
from aa.replies import inbox
from aa.apply import hr_forms
from aa.bot.router import awaiting


def _is_secret_step(key: str) -> bool:
    return key in setup_wizard.SECRET_STEPS or key.startswith("key_")


_KEYLIKE = re.compile(r"[!-~]{16,256}")                         # ключ API: латиница без пробелов


_KEYPAIR = re.compile(r"\s*[!-~]{4,}\s+[!-~]{8,}\s*")      # «app_id app_key»


def _wizard_accepts(key: str, text: str) -> bool:
    return not key.startswith("key_") or bool(_KEYLIKE.fullmatch(text.strip()))


@awaiting("w", secret=_is_secret_step, exclusive=True, accepts=_wizard_accepts)
def _aw_wizard(m, key, text, con):   # мастер настройки и анкеты: пароли и ключи удаляются из чата, значения в .env
    setup_wizard.on_text(key, text)


@awaiting("k", secret=lambda key: True, exclusive=True, accepts=lambda key, text: bool(_KEYPAIR.fullmatch(text)))
def _aw_adzuna_key(m, key, text, con):   # ключ Adzuna: сохранить в secrets/
    from aa.scoring import salary, salary_dialog
    err = salary_dialog.on_key(text)
    if err:
        kv_set(con, "await_edit", f"k:{key}")
        telegram.send(err)
        return
    countries = [c for c in salary.targets(load_config(), con) if c in salary.ADZUNA] or [
        c for c in key.split(",") if c in salary.ADZUNA]
    if not countries:
        telegram.send(tr("🔑 Ключ Adzuna сохранён. У активного профиля нет зарубежных стран поиска, поэтому сейчас он не используется. "
                "Он включится сам для профиля со странами, где есть Adzuna, или после /salary NL DE."))
        return
    telegram.send(tr("🔑 Ключ Adzuna сохранён. Собираю вакансии с вилкой по {p0}, это пара минут.", p0=', '.join(countries)))
    threading.Thread(target=salary_dialog.set_countries, args=(load_config(), countries), daemon=True).start()


@awaiting("f")
def _aw_form_answer(m, key, text, con):   # правка ответа в черновике анкеты: «7: новый ответ»
    mm = re.match(r"\s*№?\s*(\d+)\s*[:.)]\s*(.+)", text, re.S)
    if not mm:
        telegram.send(tr("Не похоже на правку анкеты, режим правки выключен. Формат: «7: новый ответ»."))
        return
    kv_set(con, "await_edit", f"f:{key}")   # режим остаётся: можно прислать следующую правку
    telegram.send(hr_forms.set_answer(con, key, int(mm.group(1)), mm.group(2))
         + tr(". Можно прислать следующую правку. Черновик целиком: /queue, чат, «Ответы на анкету»."))


@awaiting("s")
def _aw_salary(m, key, text, con):
    telegram.send(salary_dialog.on_text(con, text))


@awaiting("v")
def _aw_letter(m, key, text, con):
    con.execute("UPDATE vacancies SET letter=? WHERE rowid=?", (text, key))
    con.commit()
    body, buttons = vacancy_card(con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone())
    telegram.send(tr("Текст обновлён:\n\n") + body, buttons)


@awaiting("e")
def _aw_mail(m, key, text, con):
    con.execute("UPDATE mail_replies SET answer=? WHERE key=?", (text, key))
    con.commit()
    body, buttons = inbox.card(con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone())
    telegram.send(tr("Текст обновлён:\n\n") + body, buttons)


@awaiting("c")
def _aw_chat(m, key, text, con):
    chat_s, msg_s = key.split(":")
    con.execute("UPDATE chat_replies SET answer=? WHERE chat_id=? AND message_id=?", (text, chat_s, msg_s))
    con.commit()
    body, buttons = chat_card(con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?",
                                          (chat_s, msg_s)).fetchone())
    telegram.send(tr("Текст обновлён:\n\n") + body, buttons)
