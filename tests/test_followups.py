"""Напоминания работодателю в чате hh (aa/replies/followups.py): на 3-й и 7-й день, не больше двух, не чаще раза в
день; молчим после живого ответа, отказа, приглашения, через 14 дней и в закрытом чате. hh подменён: ничего не уходит."""
import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from base import TempEnv, example_config

from aa import core, vacancies
from aa.core import Vacancy
from aa.replies import followups

MSK = timezone(timedelta(hours=3))


def iso(days_ago: float) -> str:
    return (datetime.now(MSK) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S%z")


class FakeApi:
    def __init__(self, chats):
        self.chats = chats

    def get(self, path):
        return {"items": self.chats[path.split("/")[2]]}


class FollowUps(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()
        self.negs, self.chats, self.sent = [], {}, []
        self.fail = {}
        self._p = [mock.patch.object(followups.hh, "negotiations", side_effect=lambda t: self.negs),
                   mock.patch.object(followups.hh, "send_chat", side_effect=self._send),
                   mock.patch.object(followups, "in_work_hours", return_value=True),
                   mock.patch.object(followups.time, "sleep")]
        for p in self._p:
            p.start()
        self.tool = mock.Mock(api_client=FakeApi(self.chats))

    def tearDown(self):
        for p in self._p:
            p.stop()
        super().tearDown()

    def _send(self, t, chat, text):
        if chat in self.fail:
            raise self.fail[chat]
        self.sent.append((chat, text))

    def negotiation(self, nid, applied_days, last_text="Спасибо за отклик, рассмотрим резюме", last_days=2,
                    state="response", mine=False, ours=True):
        vid = f"9{nid}"
        if ours:
            vacancies.upsert_vacancy(self.con, Vacancy(id=f"hh:{vid}", source="hh", url="u", title="Lead"))
            self.con.execute("UPDATE vacancies SET status='applied', applied_at=? WHERE id=?",
                             ((datetime.now(timezone.utc) - timedelta(days=applied_days)).isoformat(), f"hh:{vid}"))
            self.con.commit()
        self.negs.append({"id": nid, "state": {"id": state}, "vacancy": {"id": vid, "name": f"Вакансия {nid}"}})
        self.chats[str(nid)] = [{"created_at": iso(last_days), "text": last_text,
                                 "author": {"participant_type": "applicant" if mine else "employer"}}]

    def go(self, dry=False):
        stats, errors = {}, []
        followups.run_hh(example_config(), stats, errors, self.tool, dry)
        return stats, errors

    def test_first_then_second_then_stop(self):
        self.negotiation(1, applied_days=4)
        self.go()
        self.assertEqual(self.sent, [("n1", followups.TEXTS[0].format(title="Вакансия 1"))])
        self.go()                                                           # в тот же день второй раз не пишем
        self.assertEqual(len(self.sent), 1)
        st = json.loads(core.kv_get(self.con, "fu:n1"))
        st["last"] = "2000-01-01"                                            # «вчера»
        core.kv_set(self.con, "fu:n1", json.dumps(st))
        self.go()
        self.assertEqual(len(self.sent), 1)                                  # 4-й день: второе только с 7-го
        st = json.loads(core.kv_get(self.con, "fu:n1"))
        st["start"] = (datetime.now(MSK) - timedelta(days=8)).strftime("%Y-%m-%d")
        core.kv_set(self.con, "fu:n1", json.dumps(st))
        self.go()
        self.assertEqual(self.sent[-1][1], followups.TEXTS[1].format(title="Вакансия 1"))
        st = json.loads(core.kv_get(self.con, "fu:n1"))
        st["last"] = "2000-01-01"
        core.kv_set(self.con, "fu:n1", json.dumps(st))
        self.go()
        self.assertEqual(len(self.sent), 2)                                  # больше двух — навязчиво

    def test_silence_cases(self):
        self.negotiation(1, applied_days=2)                                  # рано
        self.negotiation(2, applied_days=20)                                 # больше 14 дней
        self.negotiation(3, applied_days=4, last_text="Когда вам удобно созвониться?")   # живой ответ: отвечает chats()
        self.negotiation(4, applied_days=4, state="discard")                 # отказ
        self.negotiation(5, applied_days=4, state="invitation")              # приглашение
        self.negotiation(6, applied_days=4, ours=False)                      # отклик не из autoapply
        self.negotiation(7, applied_days=4, last_days=0.2)                   # последнее сообщение моложе 20 часов
        self.go()
        self.assertEqual(self.sent, [])

    def test_our_own_last_message_counts_as_silence(self):
        self.negotiation(1, applied_days=4, last_text="Здравствуйте, вот моё резюме", mine=True)
        self.go()
        self.assertEqual(len(self.sent), 1)

    def test_closed_chat_stops_for_good(self):
        self.negotiation(1, applied_days=4)
        self.fail["n1"] = RuntimeError("403 not_allowed")
        self.go()
        self.assertEqual(json.loads(core.kv_get(self.con, "fu:n1"))["stop"], "chat_closed")
        del self.fail["n1"]
        self.go()
        self.assertEqual(self.sent, [])

    def test_captcha_stops_pass(self):
        self.negotiation(1, applied_days=4)
        self.negotiation(2, applied_days=4)
        self.fail["n1"] = RuntimeError("captcha required")
        _, errors = self.go()
        self.assertEqual(self.sent, [])                                      # после капчи дальше не идём
        self.assertTrue(any("капч" in e for e in errors))

    def test_dry_run_and_disabled(self):
        self.negotiation(1, applied_days=4)
        self.go(dry=True)
        cfg = example_config()
        cfg["followups"] = {"enabled": False}
        followups.run_hh(cfg, {}, [], self.tool, False)
        self.assertEqual(self.sent, [])


class FollowUpsActions(FollowUps):
    """Ответ со ссылкой на форму или сроком — не шаблон; карточка в очереди владельца — не напоминаем; часы переписки."""

    def test_form_in_thanks_is_not_template(self):
        self.negotiation(2, applied_days=4, last_text="Спасибо за интерес к нашей вакансии! Заполните, пожалуйста, форму: "
                         "https://docs.google.com/forms/x Срок заполнения формы — 15 декабря.")
        self.go()
        self.assertEqual(self.sent, [])

    def test_open_owner_card_blocks_reminder(self):
        self.negotiation(3, applied_days=4)
        self.con.execute("INSERT INTO chat_replies(chat_id, message_id, status) VALUES ('n3', 1, 'pending')")
        self.con.commit()
        self.go()
        self.assertEqual(self.sent, [])

    def test_uses_chat_hours(self):
        self.negotiation(4, applied_days=4)
        with mock.patch.object(followups, "in_work_hours", side_effect=lambda cfg, key="work_hours_msk": key == "work_hours_msk"):
            self.go()                                                         # отклики 0-24, переписка — ночь
        self.assertEqual(self.sent, [])


class Deadline(TempEnv):
    def test_parse(self):
        from datetime import date
        from aa.replies.hh_chats import deadline
        today = date(2026, 12, 11)
        self.assertEqual(deadline("Срок заполнения формы — 15 декабря.", today), date(2026, 12, 15))
        self.assertEqual(deadline("пришлите до 20.12, пожалуйста", today), date(2026, 12, 20))
        self.assertEqual(deadline("ответьте до 10 января", today), date(2027, 1, 10))
        self.assertIsNone(deadline("команда до 15 человек, опыт до 3 лет", today))
