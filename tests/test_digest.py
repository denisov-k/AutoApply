"""Сообщения владельцу без шума (aa/digest): формы — только изменения и одной сводкой на все профили, итог прогона
одним сообщением, «Ждёт вас» без форм, которые сервер отправит сам, вопросы из форм с кнопками и без повторов,
карточки писем по виду. Telegram подменён."""
import json
from unittest import mock

from base import TempEnv

from aa import core, digest, report, vacancies
from aa.apply import owner, webforms
from aa.core import Vacancy
from aa.replies import inbox


class FormsDigest(TempEnv):
    def setUp(self):
        super().setUp()
        self.sent = []
        self._p = mock.patch("aa.telegram.send", lambda t, b=None: self.sent.append((t, b)) or 7)
        self._p.start()

    def tearDown(self):
        self._p.stop()
        super().tearDown()

    def res(self, vid, st, company="Acme", reason="нет входа в habr"):
        return {"id": vid, "status": st, "title": "Lead", "company": company, "reason": reason}

    def test_only_changes_and_one_message(self):
        webforms._report([self.res("v1", "login", "Яндекс"), self.res("v2", "login", "ДеФакто"),
                          self.res("v3", "submitted", "Telnyx"), self.res("v4", "captcha", "OpenAI", "длинная проза")])
        webforms._report([self.res("v1", "login", "Яндекс"), self.res("v5", "submitted", "Monzo")])  # второй профиль
        self.assertEqual(digest.flush(), 1)
        text, buttons = self.sent[0]
        self.assertIn("Отправил форм: 2", text)
        self.assertIn("нет входа в habr: форм 2", text)          # вход на сайт — одной строкой на сайт
        self.assertNotIn("длинная проза", text)                  # причина только у ошибок
        self.assertEqual(text.count("Яндекс"), 1)
        self.sent.clear()
        webforms._report([self.res("v1", "login", "Яндекс"), self.res("v4", "captcha", "OpenAI")])   # через час то же
        self.assertEqual(digest.flush(), 0)
        self.assertEqual(self.sent, [])

    def test_combined_run_for_two_profiles(self):
        rows = [["hh", 5, 1, 1], ["Telegram", 3, 0, 0], ["Сайты", 2, 1, 0]]
        for prof in ("основной", "ЕС виза"):
            digest.add("run", {"profile": prof, "dry": False, "took": 600, "rows": rows, "errors": ["adzuna: 0"],
                               "stats": {"cards_sent": 2}})
        self.assertEqual(digest.flush(), 1)
        text = self.sent[0][0]
        self.assertIn("основной", text)
        self.assertIn("ЕС виза", text)
        self.assertEqual(text.count("adzuna: 0"), 1)             # одинаковые проблемы профилей — одной строкой


class OwnerQueue(TempEnv):
    def test_server_forms_not_owner_tasks(self):
        con = core.db()
        for vid, extra in (("a:1", {"apply_url": "https://x.com/1"}), ("a:2", {"apply_url": "https://x.com/2", "form_route": "chrome"}),
                           ("a:3", {"apply_url": "https://x.com/3", "form_last": {"status": "need_owner"}})):
            vacancies.upsert_vacancy(con, Vacancy(id=vid, source="ats", url=extra["apply_url"], title=f"T{vid}", company=f"C{vid}", extra=extra))
            con.execute("UPDATE vacancies SET status='queued' WHERE id=?", (vid,))
        con.commit()
        self.assertEqual([r["id"] for r in vacancies.server_queue(con)], ["a:1"])
        self.assertEqual(sorted(r["id"] for r in vacancies.owner_queue(con)), ["a:2", "a:3"])
        self.assertIn("Сервер отправит сам: форм 1", "\n".join(report.waiting_lines(con)))


class OwnerQuestion(TempEnv):
    def test_same_open_question_not_asked_twice(self):
        con = core.db()
        core.kv_set(con, "owner_q:55", json.dumps({"q": "Most surprising metric?", "save": True, "at": __import__("time").time()}))
        with mock.patch("aa.telegram.send") as send:
            self.assertIsNone(owner.ask("Most  surprising metric?", "Amo"))
        send.assert_not_called()

    def test_skip_button(self):
        con = core.db()
        core.kv_set(con, "owner_q:56", json.dumps({"q": "Reference?", "save": True, "form_id": "", "at": 0}))
        self.assertIn("убираю", owner.button(con, "56", "skip"))
        self.assertEqual(owner.button(con, "56", "skip"), "вопрос уже закрыт")


class MailCard(TempEnv):
    def row(self, **kw):
        base = {"key": "in1", "kind": "invite", "subject": "Next step", "from_addr": "veronika@acme.com",
                "summary": "Зовут на интервью", "answer": "Спасибо!", "body": "Start here https://app.interviewflowai.com/form?id=1 "
                "or read https://acme.com/legal/terms"}
        base.update(kw)
        return base

    def test_invite_link_button_and_draft(self):
        text, buttons = inbox.card(self.row())
        flat = [b for r in buttons for b in r]
        self.assertEqual(flat[0][1], "https://app.interviewflowai.com/form?id=1")   # кнопка-ссылка на действие
        self.assertIn("e:send:in1", str(buttons))
        self.assertNotIn("interviewflowai.com/form", text)                          # длинная ссылка в тексте — доменом

    def test_noreply_has_no_reply_buttons(self):
        _, buttons = inbox.card(self.row(from_addr="support@interviewflowai.com"))
        self.assertNotIn("e:send", str(buttons))
        self.assertNotIn("e:edit", str(buttons))
