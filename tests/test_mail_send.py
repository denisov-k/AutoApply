"""Отклики письмом без кнопки (aa/apply/mail.py, [mail] auto_send): кому, один раз, статусы mail_auto → mail_sending →
applied, при сбое вакансия возвращается владельцу и не застревает. SMTP и IMAP подменены: ничего не уходит."""
import json
import os
from unittest import mock

from base import TempEnv, example_config

from aa import core, vacancies
from aa.apply import mail
from aa.core import Vacancy

ENV = {"SMTP_HOST": "smtp.example.com", "SMTP_USER": "me@example.com", "SMTP_PASSWORD": "x", "SMTP_NAME_EN": "Kirill"}


class FakeSMTP:
    def __init__(self, fail_to=()):
        self.sent, self.fail_to = [], set(fail_to)

    def send_message(self, m):
        if m["To"] in self.fail_to:
            raise OSError("550 mailbox unavailable")
        self.sent.append(m)

    def quit(self):
        pass


class MailSend(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()
        self._p = [mock.patch.dict(os.environ, ENV), mock.patch.object(mail, "save_sent"),
                   mock.patch.object(mail, "resume_for", return_value=(None, None)), mock.patch.object(mail.time, "sleep"),
                   mock.patch.object(mail.telegram, "send"), mock.patch.object(mail.telegram, "alert_once"),
                   mock.patch.object(mail.telegram, "alert_clear")]
        for p in self._p:
            p.start()
        self.smtp = FakeSMTP()
        self._c = mock.patch.object(mail, "connect", side_effect=lambda: self.smtp)
        self._c.start()

    def tearDown(self):
        self._c.stop()
        for p in self._p:
            p.stop()
        super().tearDown()

    def add(self, vid, contact="", status="queued", letter="Hello, I'm applying", source="tg", extra=None):
        vacancies.upsert_vacancy(self.con, Vacancy(id=vid, source=source, url="u", title="Lead", contact=contact, extra=extra or {}))
        self.con.execute("UPDATE vacancies SET status=?, letter=?, lang='en', score=70 WHERE id=?", (status, letter, vid))
        self.con.commit()

    def st(self, vid):
        r = self.con.execute("SELECT status, status_reason, extra FROM vacancies WHERE id=?", (vid,)).fetchone()
        return r["status"], r["status_reason"], json.loads(r["extra"])

    def send(self, cfg=None):
        stats, errors = {}, []
        mail.send_pending(cfg or example_config(), stats, errors)
        return stats, errors

    def test_email_only_vacancy_sent_once(self):
        self.add("t:1", contact="jobs@acme.io")
        stats, errors = self.send()
        self.assertEqual([m["To"] for m in self.smtp.sent], ["jobs@acme.io"])
        st, why, ex = self.st("t:1")
        self.assertEqual((st, why), ("applied", "написал на почту jobs@acme.io"))
        self.assertTrue(ex["mail_msgid"])                                     # по нему узнаём ответ работодателя
        self.assertEqual(self.smtp.sent[0]["Subject"], "Application: Lead")
        self.send()                                                           # следующий проход: второй раз не шлём
        self.assertEqual(len(self.smtp.sent), 1)
        self.assertEqual(stats["mail_sent"], 1)

    def test_auto_send_off_waits_for_button(self):
        self.add("t:1", contact="jobs@acme.io")
        cfg = example_config()
        cfg.setdefault("mail", {})["auto_send"] = False
        self.send(cfg)
        self.assertEqual(self.smtp.sent, [])
        self.assertEqual(self.st("t:1")[0], "queued")

    def test_failure_returns_to_owner(self):
        self.smtp = FakeSMTP(fail_to={"jobs@acme.io"})
        self.add("t:1", contact="jobs@acme.io")
        stats, errors = self.send()
        st, why, _ = self.st("t:1")
        self.assertEqual(st, "queued")                                       # не висит в mail_sending
        self.assertIn("не ушло", why)
        self.assertTrue(errors)

    def test_no_address_does_not_get_stuck(self):
        self.add("t:1", status="mail_auto")                                   # в очереди на письмо, но адреса нет
        self.send()
        self.assertEqual(self.smtp.sent, [])
        self.assertEqual(self.st("t:1")[0], "queued")                        # владельцу, а не навсегда в mail_sending

    def test_row_taken_by_other_process_skipped(self):
        self.add("t:1", contact="jobs@acme.io", status="mail_auto", extra={"mail_to": "jobs@acme.io"})
        con = self.con

        class Racing:   # другой процесс забирает строку между выборкой и захватом
            def execute(self, sql, *a):
                if sql.startswith("UPDATE vacancies SET status='mail_sending'"):
                    con.execute("UPDATE vacancies SET status='applied' WHERE id='t:1'")
                return con.execute(sql, *a)

            def __getattr__(self, name):
                return getattr(con, name)
        with mock.patch.object(mail, "db", return_value=Racing()):
            self.send()
        self.assertEqual(self.smtp.sent, [])                                 # второй раз не пишем

    def test_login_failure_alerts_once(self):
        self.add("t:1", contact="jobs@acme.io")
        with mock.patch.object(mail, "connect", side_effect=OSError("auth")):
            stats, errors = self.send()
        mail.telegram.alert_once.assert_called_once()
        self.assertEqual(self.st("t:1")[0], "mail_auto")                     # ждёт следующего прохода, не потеряна
        self.assertTrue(errors)
