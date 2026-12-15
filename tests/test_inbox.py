"""Письма работодателей (aa/replies/inbox.py): к какой вакансии письмо, коды и автоответы без модели, отказ строкой,
приглашение карточкой и справкой к собеседованию, рассылки не про работу пропускаются. Почта и модель подменены."""
import json
from email.message import EmailMessage
from unittest import mock

from base import TempEnv

from aa import core, vacancies
from aa.core import Vacancy
from aa.replies import inbox


def raw_mail(sender: str, subject: str, body: str, **headers) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "me@example.com"
    m["Subject"] = subject
    m["Message-ID"] = headers.pop("msgid", "<m1@x>")
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m.as_bytes()


class FakeImap:
    def __init__(self, raw: bytes):
        self.raw = raw

    def uid(self, cmd, uid, what):
        return "OK", [(b"1 (BODY[] {1})", self.raw)]


class Match(TempEnv):
    def setUp(self):
        super().setUp()
        con = core.db()
        for vid, company, url, extra in (
                ("a:1", "Acme Robotics", "https://jobs.lever.co/acme/1", {"mail_msgid": "<sent-1@me>"}),
                ("a:2", "Globex", "https://careers.globex.com/jobs/2", {}),
                ("a:3", "Initech", "https://boards.greenhouse.io/initech/3", {})):
            vacancies.upsert_vacancy(con, Vacancy(id=vid, source="ats", url=url, title="Lead", company=company, extra=extra))
            con.execute("UPDATE vacancies SET status='done', applied_at=? WHERE id=?", (core.now_iso(), vid))
        con.commit()
        self.rows = inbox._candidates(con)

    def match(self, sender, subject="", body="", **h):
        import email
        msg = email.message_from_bytes(raw_mail(sender, subject, body, **h))
        r = inbox._match(self.rows, msg, sender, subject, body)
        return r["id"] if r else None

    def test_rules(self):
        self.assertEqual(self.match("hr@whoever.io", "Re: hi", In_Reply_To="<sent-1@me>"), "a:1")   # ответ на наше письмо
        self.assertEqual(self.match("talent@globex.com", "Next steps"), "a:2")                        # домен компании
        self.assertEqual(self.match("anna@gmail.com", "Your application at Initech"), "a:3")          # название в теме
        self.assertIsNone(self.match("anna@gmail.com", "Hello"))      # почтовый сервис: по домену не угадываем
        self.assertIsNone(self.match("noreply@greenhouse.io", "Update"))   # ATS — общий домен, не компания

    def test_clean_cuts_quote(self):
        body = "Thanks, see you Monday.\n\nOn Mon, 1 Dec 2026 at 10:00 Kirill wrote:\n> my letter\n> more"
        self.assertEqual(inbox._clean(body), "Thanks, see you Monday.")


class Handle(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()
        vacancies.upsert_vacancy(self.con, Vacancy(id="a:2", source="ats", url="https://careers.globex.com/jobs/2",
                                                   title="Lead", company="Globex"))
        self.con.execute("UPDATE vacancies SET status='done', applied_at=? WHERE id='a:2'", (core.now_iso(),))
        self.con.commit()
        self._p = [mock.patch.object(inbox.telegram, "send"), mock.patch.object(inbox, "_classify"),
                   mock.patch.object(inbox.subscribe, "subs", return_value=[]), mock.patch.object(inbox.time, "sleep")]
        self.send, self.classify = [p.start() for p in self._p][:2]

    def tearDown(self):
        for p in self._p:
            p.stop()
        super().tearDown()

    def handle(self, raw, uid=b"10"):
        stats, calls = {}, [0]
        inbox._handle(self.con, FakeImap(raw), "INBOX", uid, inbox._candidates(self.con), "me@example.com", stats, calls,
                      alerts=False)
        return stats, calls[0]

    def stored(self, uid="in10"):
        return self.con.execute("SELECT kind, status, vacancy_id, answer FROM mail_replies WHERE key=?", (uid,)).fetchone()

    def test_code_mail_kept_for_forms_without_model(self):
        _, calls = self.handle(raw_mail("no-reply@greenhouse.io", "Your security code", "Code: 4F7K2Q"))
        self.assertEqual(self.stored()["kind"], "code")
        self.assertEqual(calls, 0)
        self.send.assert_not_called()

    def test_ack_without_model_and_silently(self):
        _, calls = self.handle(raw_mail("talent@globex.com", "Thank you for applying to Globex", "We received it."))
        self.assertEqual((self.stored()["kind"], self.stored()["vacancy_id"]), ("ack", "a:2"))
        self.assertEqual(calls, 0)
        self.send.assert_not_called()

    def test_reply_in_ack_thread_goes_to_model(self):
        self.classify.return_value = {"kind": "question", "summary": "ставка и интервью", "answer": ""}
        _, calls = self.handle(raw_mail("veronika@globex.teamtailor-mail.com", "Ответ: We have received your application!",
                                        "Кирилл, добрый день! Направлю ссылку на интервью.", In_Reply_To="<x@me>"))
        self.assertEqual((calls, self.stored()["kind"]), (1, "question"))
        self.send.assert_called_once()

    def test_reject_is_a_line(self):
        self.classify.return_value = {"kind": "reject", "vacancy": None, "summary": "отказ"}
        stats, calls = self.handle(raw_mail("talent@globex.com", "Your application", "Unfortunately we decided..."))
        self.assertEqual(calls, 1)
        self.assertEqual((self.stored()["kind"], self.stored()["status"]), ("reject", "seen"))
        self.assertIn("Отказ", self.send.call_args[0][0])
        self.assertEqual(stats["mail_reject"], 1)

    def test_invite_card_and_interview_prep(self):
        self.classify.return_value = {"kind": "invite", "summary": "приглашение на звонок", "answer": "Спасибо, вторник подходит."}
        with mock.patch("aa.replies.interview.prepare") as prep:
            self.handle(raw_mail("talent@globex.com", "Interview invitation", "Can we talk on Tuesday?"))
        row = self.stored()
        self.assertEqual((row["kind"], row["status"], row["vacancy_id"]), ("invite", "pending", "a:2"))
        text, buttons = self.send.call_args[0]
        self.assertIn("Спасибо, вторник подходит.", text)                    # черновик ответа в карточке
        self.assertIn("e:send:in10", str(buttons))                           # отправляет владелец кнопкой
        prep.assert_called_once_with("a:2")
        extra = json.loads(self.con.execute("SELECT extra FROM vacancies WHERE id='a:2'").fetchone()[0])
        self.assertEqual(extra["mail_reply"]["kind"], "invite")

    def test_newsletter_and_repeats_skipped(self):
        self.handle(raw_mail("news@shop.com", "Big sale", "50% off", List_Unsubscribe="<mailto:x@shop.com>"))
        self.assertIsNone(self.stored())
        self.handle(raw_mail("me@example.com", "Interview", "my own mail"), uid=b"11")   # своё письмо
        self.assertIsNone(self.stored("in11"))
        self.classify.return_value = {"kind": "question", "answer": "ok"}
        raw = raw_mail("talent@globex.com", "Question about your application", "When can you start?")
        self.handle(raw)
        self.handle(raw)                                                      # то же письмо второй раз
        self.assertEqual(self.classify.call_count, 1)


class Confirm(Handle):
    """Письмо «завершите отклик по ссылке» (JOIN и др.): вакансия снова в очереди форм со ссылкой из письма."""

    def raw(self, uid_msg="<c1@x>"):
        m = EmailMessage()
        m["From"], m["To"], m["Subject"], m["Message-ID"] = ("noreply@join.com", "me@example.com",
                                                            "Complete your application to Globex", uid_msg)
        m.set_content("Your application is almost complete but it will not be submitted until you finalize it.")
        m.add_alternative('<p>Your application is almost complete.</p>'
                          '<a href="https://join.com/legal">Legal</a>'
                          '<a href="https://join.com/apply/finish?t=abc">Complete application</a>', subtype="html")
        return m.as_bytes()

    def extra(self):
        return json.loads(self.con.execute("SELECT extra FROM vacancies WHERE id='a:2'").fetchone()[0])

    def test_reopens_form_with_link(self):
        _, calls = self.handle(self.raw())
        self.assertEqual(calls, 0)                                            # без модели
        self.assertEqual(self.con.execute("SELECT status FROM vacancies WHERE id='a:2'").fetchone()[0], "queued")
        self.assertEqual(self.extra()["confirm_url"], "https://join.com/apply/finish?t=abc")
        self.assertEqual((self.stored()["kind"], self.stored()["status"]), ("confirm", "seen"))
        self.assertIn("не завершён", self.send.call_args[0][0])
        job = self.con.execute("SELECT payload FROM jobs WHERE kind='forms'").fetchone()   # сразу, ссылка живёт час
        self.assertTrue(json.loads(job[0])["only"].startswith("v"))

    def test_expired_link_retries_from_scratch(self):
        from aa.apply import webforms
        self.handle(self.raw())
        r = self.con.execute("SELECT rowid,* FROM vacancies WHERE id='a:2'").fetchone()
        webforms._apply(self.con, r, {"status": "error", "reason": "Login link expired"}, {})
        self.assertNotIn("confirm_url", self.extra())
        self.assertEqual(self.extra()["confirm_n"], 0)       # новое письмо после повтора — снова «первое»

    def test_second_mail_goes_to_chrome(self):
        self.handle(self.raw())
        self.handle(self.raw("<c0@x>"), uid=b"12")                          # напоминание до попытки сервера
        self.assertNotIn("form_route", self.extra())
        self.con.execute("UPDATE vacancies SET status='done' WHERE id='a:2'")   # сервер дописал форму, письмо снова
        self.con.commit()
        self.handle(self.raw("<c2@x>"), uid=b"11")
        self.assertEqual(self.extra()["form_route"], "chrome")
        self.assertIn("Chrome", self.send.call_args[0][0])

    def test_link_choice(self):
        links = [("Unsubscribe", "https://join.com/u"), ("Otherworldly", "https://join.com/c/x")]
        self.assertEqual(inbox.confirm_link(links, "join.com"), "https://join.com/c/x")   # нет кнопки: ссылка на сайт
        self.assertEqual(inbox.confirm_link([("Unsubscribe", "https://join.com/u")], "join.com"), "")

    def test_form_session_uses_link_and_clears_it(self):
        from aa.apply import webforms
        self.handle(self.raw())
        self.assertIn("https://join.com/apply/finish?t=abc", webforms._confirm_note(self.extra()["confirm_url"]))
        r = self.con.execute("SELECT rowid,* FROM vacancies WHERE id='a:2'").fetchone()
        webforms._apply(self.con, r, {"status": "submitted"}, {})
        self.assertNotIn("confirm_url", self.extra())
        self.assertEqual(self.con.execute("SELECT status FROM vacancies WHERE id='a:2'").fetchone()[0], "done")
