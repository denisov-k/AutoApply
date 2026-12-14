"""Конвейер: сбор, чаты hh, обход профилей, подбор компаний."""
from unittest import mock

from base import TempEnv, example_config

from aa import core
from aa import vacancies
from aa.core import Vacancy
from aa.apply import original
from aa.replies import hh_chats
from aa.pipeline import collect as pipe_collect
from aa.pipeline import score as pipe_score
from aa.pipeline import act as pipe_act


class Collect(TempEnv):
    def test_collect_by_registry(self):
        from aa.collectors import registry
        fake = registry.Source("fake", "Тест", lambda c: iter([Vacancy(id="fake:1", source="fake", url="u", title="Team Lead"),
                                                               Vacancy(id="fake:2", source="fake", url="u", title="Senior Dev")]))
        off = registry.Source("off", "Выключен", lambda c: iter([Vacancy(id="off:1", source="off", url="u", title="x")]))
        cfg = example_config()
        cfg["boards"]["fake"] = True
        stats, errors = {}, []
        with mock.patch.dict(registry.BY_NAME, {"fake": fake, "off": off}):
            pipe_collect.collect(cfg, ["fake", "off", "нет-такого"], stats, errors, None)
        self.assertEqual(errors, [])
        self.assertEqual(stats["new"], {"fake": 2})        # выключенный и неизвестный не попадают в отчёт
        n = core.db().execute("SELECT count(*) FROM vacancies WHERE source='fake'").fetchone()[0]
        self.assertEqual(n, 2)


class BotQuestionnaire(TempEnv):
    def test_long_answer_to_bot_not_sent(self):
        hours = mock.patch.object(hh_chats, "in_work_hours", return_value=True)   # тест не зависит от времени суток
        hours.start()
        self.addCleanup(hours.stop)
        from aa.scoring import brain
        from aa import hh
        chat = {"chat_id": "n1", "message_id": 1, "is_bot": True, "vacancy": "AI", "company": "X", "state": "response",
                "history": "Работодатель: подготовил несколько вопросов\nРаботодатель: Готовы к переезду?"}
        long = "Здравствуйте! Да, готов к переезду, переезжаю один, визы не нужны."
        cfg = example_config()
        cfg.setdefault("chats", {})["auto_reply"] = True
        with mock.patch.object(hh, "pending_chats", return_value=[chat]), \
                mock.patch.object(brain, "answer_chats", return_value=[{"chat_id": "n1", "answer": long}]), \
                mock.patch.object(hh, "send_chat") as send_chat, mock.patch.object(hh_chats, "alert_chat") as alert, \
                mock.patch.object(hh_chats, "load_config", return_value=cfg), mock.patch("aa.telegram.send"):
            hh_chats.chats({}, [], object(), False)
        send_chat.assert_not_called()
        alert.assert_called_once()
        with mock.patch.object(hh, "pending_chats", return_value=[dict(chat, message_id=2)]), \
                mock.patch.object(brain, "answer_chats", return_value=[{"chat_id": "n1", "answer": "Да"}]), \
                mock.patch.object(hh, "send_chat") as send_chat, mock.patch.object(hh_chats, "load_config", return_value=cfg), \
                mock.patch("aa.telegram.send"):
            hh_chats.chats({}, [], object(), False)
        send_chat.assert_called_once_with(mock.ANY, "n1", "Да")


class ForEachProfile(TempEnv):
    def test_visits_enabled_and_restores_active(self):
        from aa import profiles
        state = {"active": "основной"}
        seen = []

        def switch(name, con=None, internal=False):
            state["active"] = name
            return ""
        with mock.patch.object(profiles, "active", side_effect=lambda con=None: state["active"]), \
                mock.patch.object(profiles, "enabled", return_value=["основной", "ЕС виза"]), \
                mock.patch.object(profiles, "switch", side_effect=switch):
            profiles.for_each_enabled(lambda: seen.append(state["active"]), mock.Mock(dry_run=False))
        self.assertEqual(seen, ["основной", "ЕС виза"])
        self.assertEqual(state["active"], "основной")      # активный профиль вернулся

    def test_single_profile_runs_once(self):
        from aa import profiles
        seen = []
        with mock.patch.object(profiles, "active", return_value="основной"), \
                mock.patch.object(profiles, "enabled", return_value=["основной"]):
            profiles.for_each_enabled(lambda: seen.append(1), mock.Mock(dry_run=False))
        self.assertEqual(seen, [1])


class CompanyDiscovery(TempEnv):
    def test_rank_and_triage_budget(self):
        from aa.discovery import companies as dc
        big = {"it": {"ats": "greenhouse", "slug": "big", "name": "Big"}, "total": 400,
               "fit": [{"title": f"Engineer {i}", "location": "Berlin", "text": ""} for i in range(60)]}
        visa = {"it": {"ats": "lever", "slug": "visa", "name": "Visa"}, "total": 20,
                "fit": [{"title": "Backend Engineer", "location": "Amsterdam", "text": "We offer visa sponsorship"}]}
        from aa.scoring import triage
        with mock.patch.object(triage, "keep", return_value=None):          # модель не ответила: считаем все
            passed = dc._triaged([big, visa])
        self.assertEqual(passed, {"big": dc.PER_COMPANY, "visa": 1})       # от компании не больше PER_COMPANY
        big["passed"], visa["passed"] = passed["big"], passed["visa"]
        self.assertEqual(sorted([big, visa], key=dc._rank)[0]["it"]["slug"], "visa")   # виза первой

    def test_prune_useless_company(self):
        from datetime import date, timedelta
        from aa.discovery import companies as dc
        con = core.db()
        old = (date.today() - timedelta(days=30)).isoformat()
        p = self.tmp / "companies.txt"
        p.write_text(f"greenhouse:dead   # Dead (добавлено {old})\nlever:good   # Good (добавлено {old})\n", encoding="utf-8")
        for i in range(3):
            vacancies.upsert_vacancy(con, Vacancy(id=f"ats:gh:dead:{i}", source="ats", url="u", title=f"t{i}", company="Dead"))
        vacancies.upsert_vacancy(con, Vacancy(id="ats:lever:good:1", source="ats", url="u", title="x", company="Good"))
        con.execute("UPDATE vacancies SET score=20 WHERE id LIKE 'ats:gh:dead:%'")
        con.execute("UPDATE vacancies SET score=80 WHERE id='ats:lever:good:1'")
        con.commit()
        self.assertEqual(dc._prune(con, p, {"limits": {"min_score_apply": 60}}), ["greenhouse:dead"])
        text = p.read_text(encoding="utf-8")
        self.assertIn("# off", text.splitlines()[0])
        self.assertTrue(text.splitlines()[1].startswith("lever:good"))



class ScoreStage(TempEnv):
    """Этап оценки: пороги из [limits], вилка неизвестна / ниже порога, пустое письмо, дубль уже одобренной."""

    def test_thresholds_and_duplicates(self):
        from aa.scoring import brain
        con = core.db()
        for vid, title, company in (("a:ok", "Lead A", "A"), ("a:low", "Lead B", "B"), ("a:nosal", "Lead C", "C"),
                                    ("a:salno", "Lead D", "D"), ("a:noletter", "Lead E", "E"), ("a:dup", "Lead F", "F")):
            vacancies.upsert_vacancy(con, Vacancy(id=vid, source="ats", url="u", title=title, company=company))
        con.execute("UPDATE vacancies SET status='ready'")
        vacancies.upsert_vacancy(con, Vacancy(id="b:f", source="other", url="u", title="Lead F2", company="F2"))
        con.execute("UPDATE vacancies SET status='queued', company='F', title='Lead F' WHERE id='b:f'")   # уже в очереди
        con.commit()
        answers = {"a:ok": {"score": 70, "letter": "Hi"},
                   "a:low": {"score": 50, "letter": "Hi", "reason": "не та роль"},
                   "a:nosal": {"score": 61, "letter": "Hi", "salary_ok": "unknown"},   # без вилки нужно 62
                   "a:salno": {"score": 90, "letter": "Hi", "salary_ok": "no"},
                   "a:noletter": {"score": 80, "letter": ""},
                   "a:dup": {"score": 85, "letter": "Hi", "company": "F", "title": "Lead F"}}

        def fake(batch, tag, cfg=None):
            return [dict(answers[v.id], id=v.id) for v in batch]
        cfg = example_config()
        stats, errors = {}, []
        with mock.patch.object(brain, "score_batch", side_effect=fake):
            pipe_score.score(cfg, stats, errors)
        st = {r["id"]: (r["status"], r["status_reason"] or "") for r in con.execute("SELECT id, status, status_reason FROM vacancies")}
        self.assertEqual(errors, [])
        self.assertEqual(stats["scored"], 6)
        self.assertEqual(st["a:ok"][0], "scored")
        self.assertEqual(st["a:low"], ("rejected", "не та роль"))
        self.assertEqual(st["a:nosal"][0], "rejected")
        self.assertEqual(st["a:salno"][0], "rejected")
        self.assertEqual(st["a:noletter"][0], "rejected")
        self.assertEqual(st["a:dup"], ("rejected", "дубль b:f"))
        self.assertEqual(stats["duplicates"], 1)


class ActStage(TempEnv):
    """Отклики: сайты в очередь, hh сам в пределах лимита запуска, пробный режим ничего не отправляет."""

    def setup_rows(self):
        con = core.db()
        for vid, src in (("hh:1", "hh"), ("hh:2", "hh"), ("ats:1", "ats")):
            vacancies.upsert_vacancy(con, Vacancy(id=vid, source=src, url="u", title=vid, extra={"hh_id": vid[3:]}))
        con.execute("UPDATE vacancies SET status='scored', score=70, letter='Hi', resume_variant='B'")
        con.commit()
        return con

    def run_act(self, dry: bool):
        from aa import hh
        cfg = example_config()
        cfg["limits"]["max_auto_applies_per_run"] = 1
        stats, errors = {}, []
        with mock.patch.object(pipe_act, "in_work_hours", return_value=True), \
                mock.patch.object(original, "ensure_original", return_value=True), \
                mock.patch.object(hh, "resume_map", return_value={"B": "r1"}), \
                mock.patch.object(hh, "apply", return_value="ok") as apply:
            pipe_act.act(cfg, stats, errors, object(), dry)
        return stats, apply

    def test_limit_per_run(self):
        con = self.setup_rows()
        stats, apply = self.run_act(dry=False)
        st = dict(con.execute("SELECT id, status FROM vacancies"))
        self.assertEqual(apply.call_count, 1)                        # лимит запуска: один отклик
        self.assertEqual(sorted(st.values()), ["applied", "queued", "scored"])   # второй hh ждёт следующего запуска
        self.assertEqual(st["ats:1"], "queued")
        self.assertEqual((stats["applied"], stats["queued"]), (1, 1))

    def test_dry_run_sends_nothing(self):
        con = self.setup_rows()
        stats, apply = self.run_act(dry=True)
        apply.assert_not_called()
        st = dict(con.execute("SELECT id, status FROM vacancies"))
        self.assertEqual((st["hh:1"], st["hh:2"]), ("scored", "scored"))
