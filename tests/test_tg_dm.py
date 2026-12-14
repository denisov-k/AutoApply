"""Сообщения рекрутёрам с аккаунта владельца (aa/apply/tg_dm.py): лимиты, пауза после ограничения Telegram, только
людям, повторное письмо тому же рекрутёру, напоминания. Telegram подменён: ничего не уходит."""
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from base import TempEnv, example_config

from aa import core, vacancies
from aa.apply import tg_dm
from aa.core import Vacancy


class PeerFloodError(Exception):
    pass


class FloodWaitError(Exception):
    pass


class UserPrivacyRestrictedError(Exception):
    pass


TGE = SimpleNamespace(PeerFloodError=PeerFloodError, FloodWaitError=FloodWaitError,
                      UserPrivacyRestrictedError=UserPrivacyRestrictedError)


class User:   # tg_dm пишет только тому, у кого тип сущности User и не бот
    def __init__(self, bot=False):
        self.bot = bot


class Channel:
    pass


class FakeClient:
    def __init__(self, entities=None, fail=None):
        self.entities, self.fail, self.sent = entities or {}, fail or {}, []

    def get_entity(self, user):
        return self.entities.get(user, User())

    def send_message(self, user, text):
        if user in self.fail:
            raise self.fail[user]
        self.sent.append((user, text))

    def send_file(self, user, path, caption="", attributes=None):
        self.send_message(user, caption)


def cfg(**tg):
    c = example_config()
    c["telegram"].update({"dm_hours": "0-24", "dm_per_day": 25, "dm_per_hour": 5, **tg})
    return c


class Limits(TempEnv):
    def test_pause_hours_and_rates(self):
        con = core.db()
        self.assertEqual(tg_dm._can_send(con, cfg()), (True, ""))
        self.assertFalse(tg_dm._can_send(con, cfg(dm_hours="0-0"))[0])                  # вне часов
        core.kv_set(con, "dm_times", ",".join(str(time.time() - 60) for _ in range(5)))
        self.assertEqual(tg_dm._can_send(con, cfg())[1], "часовой лимит")
        self.assertEqual(tg_dm._can_send(con, cfg(dm_per_day=5))[1], "дневной лимит")
        core.kv_set(con, "dm_times", ",".join(str(time.time() - 2 * 86400) for _ in range(50)))   # старые не считаются
        self.assertTrue(tg_dm._can_send(con, cfg())[0])
        core.kv_set(con, "dm_pause_until", str(time.time() + 3600))
        self.assertFalse(tg_dm._can_send(con, cfg())[0])                                 # пауза после ограничения


class SendRows(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()
        self._p = [mock.patch.object(tg_dm.time, "sleep"), mock.patch.object(tg_dm, "resume_for", return_value=(None, None)),
                   mock.patch.object(tg_dm.telegram, "send"),
                   mock.patch.object(tg_dm, "followup_text", return_value="Ещё одна вакансия у вас")]   # текст пишет модель
        self.alerts = [p.start() for p in self._p][2]

    def tearDown(self):
        for p in self._p:
            p.stop()
        super().tearDown()

    def add(self, vid, user, followup=False):
        vacancies.upsert_vacancy(self.con, Vacancy(id=vid, source="tg", url="u", title=vid,
                                                   extra={"dm_user": user, "dm_followup": followup}))
        self.con.execute("UPDATE vacancies SET status='tg_auto', letter=? WHERE id=?", (f"Письмо {vid}", vid))
        self.con.commit()

    def run_rows(self, client, max_now=5):
        rows = self.con.execute("SELECT rowid,* FROM vacancies WHERE status='tg_auto' ORDER BY rowid").fetchall()
        stats, errors = {}, []
        tg_dm._send_rows(client, self.con, rows, cfg(), stats, errors, max_now, TGE)
        return stats, errors

    def status(self, vid):
        r = self.con.execute("SELECT status, status_reason FROM vacancies WHERE id=?", (vid,)).fetchone()
        return r["status"], r["status_reason"]

    def test_only_people_and_record_send(self):
        self.add("t:1", "jane_hr")
        self.add("t:2", "jobs_channel")
        self.add("t:3", "some_bot")
        c = FakeClient(entities={"jobs_channel": Channel(), "some_bot": User(bot=True)})
        stats, errors = self.run_rows(c)
        self.assertEqual(c.sent, [("jane_hr", "Письмо t:1")])
        self.assertEqual(self.status("t:1")[0], "applied")
        self.assertEqual(self.status("t:2")[0], "queued")                    # канал: писать некому
        self.assertEqual(self.status("t:3")[0], "queued")                    # бот
        self.assertTrue(core.kv_get(self.con, "dm_user:jane_hr"))           # запомнили, кому писали
        self.assertEqual(len(tg_dm._sent_times(self.con)), 1)              # для лимитов
        self.assertEqual(stats["dm_sent"], 1)

    def test_flood_pauses_and_keeps_row(self):
        self.add("t:1", "jane_hr")
        self.add("t:2", "bob_hr")
        c = FakeClient(fail={"jane_hr": PeerFloodError()})
        stats, errors = self.run_rows(c)
        self.assertEqual(c.sent, [])                                         # после ограничения дальше не пишем
        self.assertEqual(self.status("t:1")[0], "tg_auto")                   # вакансия ждёт, не потеряна
        self.assertEqual(self.status("t:2")[0], "tg_auto")
        self.assertGreater(float(core.kv_get(self.con, "dm_pause_until")), time.time() + 80000)
        self.assertTrue(errors)
        self.alerts.assert_called_once()                                     # владелец узнал

    def test_privacy_error_goes_to_owner_queue(self):
        self.add("t:1", "jane_hr")
        c = FakeClient(fail={"jane_hr": UserPrivacyRestrictedError()})
        self.run_rows(c)
        st, why = self.status("t:1")
        self.assertEqual(st, "queued")
        self.assertIn("UserPrivacyRestrictedError", why)

    def test_same_recruiter_again(self):
        core.kv_set(self.con, "dm_user:jane_hr", str(time.time() - 86400))   # писали вчера
        self.add("t:1", "jane_hr")                       # без пометки «дополнение»: не писать второй раз
        self.add("t:2", "jane_hr", followup=True)        # дополнение в тот же чат
        c = FakeClient()
        self.run_rows(c)
        self.assertEqual(self.status("t:1")[0], "queued")
        self.assertEqual(self.status("t:2"), ("applied", "дополнил @jane_hr в Telegram"))
        self.assertEqual(len(c.sent), 1)
        self.assertEqual(c.sent[0][1], "Ещё одна вакансия у вас")            # короткое дополнение, не письмо целиком
        self.assertEqual(core.kv_get(self.con, "dm_more:jane_hr"), "1")

    def test_max_per_pass(self):
        for i in range(4):
            self.add(f"t:{i}", f"user_{i}x")
        c = FakeClient()
        stats, _ = self.run_rows(c, max_now=2)
        self.assertEqual(len(c.sent), 2)
        self.assertEqual(stats["dm_wait"], "лимит тика")


class QueueDm(TempEnv):
    def test_followup_limit(self):
        con = core.db()
        vacancies.upsert_vacancy(con, Vacancy(id="t:1", source="tg", url="u", title="x", contact="@jane_hr",
                                              extra={"channel": "somejobs"}))
        con.commit()
        row = con.execute("SELECT rowid,* FROM vacancies WHERE id='t:1'").fetchone()
        core.kv_set(con, "dm_user:jane_hr", str(time.time()))
        core.kv_set(con, "dm_more:jane_hr", str(tg_dm.MAX_FOLLOWUPS))
        with mock.patch.object(tg_dm, "configured", return_value=True), \
                mock.patch.object(tg_dm, "SESSION", self.tmp / "s"), mock.patch.object(tg_dm, "_is_person", return_value=True):
            (self.tmp / "s.session").write_text("x")
            msg = tg_dm.queue_dm(con, row)
        self.assertIn("дальше лучше вручную", msg)                           # слишком много вакансий одному рекрутёру
        self.assertNotEqual(con.execute("SELECT status FROM vacancies WHERE id='t:1'").fetchone()[0], "tg_auto")


class Pings(TempEnv):
    def test_schedule(self):
        con = core.db()
        now = datetime.now(timezone.utc)
        for vid, days in (("t:a", 1), ("t:b", 4), ("t:c", 8), ("t:d", 20)):
            vacancies.upsert_vacancy(con, Vacancy(id=vid, source="tg", url="u", title=vid))
            con.execute("UPDATE vacancies SET status='applied', status_reason='написал @u_' || ? || ' в Telegram', applied_at=? WHERE id=?",
                        (vid[-1], (now - timedelta(days=days)).isoformat(timespec="seconds"), vid))
        con.commit()
        core.kv_set(con, "dm_ping:t:c", json.dumps({"n": 2, "last": "2000-01-01"}))   # оба напоминания уже были
        ids = {r["id"] for r in tg_dm._ping_candidates(con, cfg())}
        self.assertEqual(ids, {"t:b"})   # 1 день — рано; 8 дней — напоминания кончились; 20 — старше 14 дней
        core.kv_set(con, "dm_ping:t:b", "replied")
        self.assertEqual(tg_dm._ping_candidates(con, cfg()), [])                         # ответил — не пингуем
