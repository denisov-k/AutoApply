"""Воронка откликов (aa/funnel.py): исход каждого отклика (автоответ и просмотр — не ответ), разрезы, подсказки."""
import json
from datetime import datetime, timedelta, timezone

from base import TempEnv

from aa import core, funnel, vacancies
from aa.core import Vacancy


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


class Funnel(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()
        self.n = 0

    def vac(self, source="ats", why="форма отправлена с сервера", days=20, hh_state=None, mail=None, score=85,
            location="Berlin, Germany", url="https://job-boards.greenhouse.io/acme/jobs/1", dm=False):
        self.n += 1
        vid = f"{source}:{self.n}"
        vacancies.upsert_vacancy(self.con, Vacancy(id=vid, source=source, url=url, title=f"Lead {self.n}",
                                                   company="Acme", location=location, extra={"apply_url": url}))
        self.con.execute("UPDATE vacancies SET status='done', status_reason=?, applied_at=?, hh_state=?, score=? WHERE id=?",
                         (why, ago(days), hh_state, score, vid))
        if mail:
            self.con.execute("INSERT INTO mail_replies(key, vacancy_id, kind) VALUES (?,?,?)", (f"m{self.n}", vid, mail))
        if dm:
            core.kv_set(self.con, f"dm_ping:{vid}", "replied")
        self.con.commit()
        return vid

    def test_outcomes(self):
        self.vac(mail="ack")                                   # автоответ — не ответ: тишина
        self.vac(mail="invite")
        self.vac(mail="test")                                  # тестовое — шаг вперёд
        self.vac(source="hh", why="резюме A", hh_state="response")   # просмотр — не ответ
        self.vac(source="hh", why="резюме A", hh_state="discard")
        self.vac(source="tg", why="написал @hr в Telegram", dm=True)
        self.vac(days=3)                                       # рано: ждём
        res = {x["id"]: (x["result"], x["канал"]) for x in funnel.outcomes(self.con)}
        self.assertEqual(list(res.values()), [("silence", "форма: сервер"), ("invite", "форма: сервер"),
                                              ("invite", "форма: сервер"), ("silence", "hh"), ("reject", "hh"),
                                              ("reply", "Telegram"), ("waiting", "форма: сервер")])
        x = funnel.outcomes(self.con)[0]
        self.assertEqual((x["страна"], x["система"], x["оценка"]), ("DE", "greenhouse", "80–89"))

    def test_table_and_text(self):
        for _ in range(3):
            self.vac(mail="reject")
        self.vac(days=2)
        rows = funnel.table(funnel.outcomes(self.con), "канал")
        self.assertEqual((rows[0]["sent"], rows[0]["replied"], rows[0]["waiting"]), (4, 3, 1))
        self.assertEqual(funnel._rate(rows[0]), 0.75)         # от отправленных; «ждём» видно отдельно
        text = funnel.text(con=self.con)
        self.assertIn("Отправлено 4", text)
        self.assertIn("отказы 3", text)

    def test_advice_dead_channel_and_threshold(self):
        for i in range(funnel.MIN_SENT):
            self.vac(source="arbeitnow", why="форма отправлена из Chrome", score=72, url="https://arbeitnow.com/x",
                     location="")
        for i in range(funnel.MIN_SENT):
            self.vac(score=92, mail="reject" if i % 2 else "invite")
        tips = " ".join(funnel.advice(funnel.outcomes(self.con)))
        self.assertIn("«форма: Chrome»", tips)                 # канал без ответов
        self.assertIn("«arbeitnow»", tips)
        self.assertIn("поднять до 80", tips)                   # ниже 80 ответов нет

    def test_empty(self):
        self.assertIn("нет", funnel.text(con=self.con))
