"""Конвейер: сбор, чаты hh, обход профилей, подбор компаний."""
from unittest import mock

from base import TempEnv, example_config

from aa import core
from aa import vacancies
from aa.core import Vacancy


class Collect(TempEnv):
    def test_collect_by_registry(self):
        from aa import pipeline as run
        from aa.collectors import registry
        fake = registry.Source("fake", "Тест", lambda c: iter([Vacancy(id="fake:1", source="fake", url="u", title="Team Lead"),
                                                               Vacancy(id="fake:2", source="fake", url="u", title="Senior Dev")]))
        off = registry.Source("off", "Выключен", lambda c: iter([Vacancy(id="off:1", source="off", url="u", title="x")]))
        cfg = example_config()
        cfg["boards"]["fake"] = True
        stats, errors = {}, []
        with mock.patch.dict(registry.BY_NAME, {"fake": fake, "off": off}):
            run.collect(cfg, ["fake", "off", "нет-такого"], stats, errors, None)
        self.assertEqual(errors, [])
        self.assertEqual(stats["new"], {"fake": 2})        # выключенный и неизвестный не попадают в отчёт
        n = core.db().execute("SELECT count(*) FROM vacancies WHERE source='fake'").fetchone()[0]
        self.assertEqual(n, 2)


class BotQuestionnaire(TempEnv):
    def test_long_answer_to_bot_not_sent(self):
        from aa import pipeline as run
        hours = mock.patch.object(run, "in_work_hours", return_value=True)   # тест не зависит от времени суток
        hours.start()
        self.addCleanup(hours.stop)
        from aa.scoring import brain
        from aa.apply import hh
        chat = {"chat_id": "n1", "message_id": 1, "is_bot": True, "vacancy": "AI", "company": "X", "state": "response",
                "history": "Работодатель: подготовил несколько вопросов\nРаботодатель: Готовы к переезду?"}
        long = "Здравствуйте! Да, готов к переезду, переезжаю один, визы не нужны."
        cfg = example_config()
        cfg.setdefault("chats", {})["auto_reply"] = True
        with mock.patch.object(hh, "pending_chats", return_value=[chat]), \
                mock.patch.object(brain, "answer_chats", return_value=[{"chat_id": "n1", "answer": long}]), \
                mock.patch.object(hh, "send_chat") as send_chat, mock.patch.object(run, "alert_chat") as alert, \
                mock.patch.object(run, "load_config", return_value=cfg), mock.patch("aa.telegram.send"):
            run.chats({}, [], object(), False)
        send_chat.assert_not_called()
        alert.assert_called_once()
        with mock.patch.object(hh, "pending_chats", return_value=[dict(chat, message_id=2)]), \
                mock.patch.object(brain, "answer_chats", return_value=[{"chat_id": "n1", "answer": "Да"}]), \
                mock.patch.object(hh, "send_chat") as send_chat, mock.patch.object(run, "load_config", return_value=cfg), \
                mock.patch("aa.telegram.send"):
            run.chats({}, [], object(), False)
        send_chat.assert_called_once_with(mock.ANY, "n1", "Да")


class ForEachProfile(TempEnv):
    def test_visits_enabled_and_restores_active(self):
        from aa import pipeline as run
        from aa import profiles
        state = {"active": "основной"}
        seen = []

        def switch(name, con=None, internal=False):
            state["active"] = name
            return ""
        with mock.patch.object(profiles, "active", side_effect=lambda con=None: state["active"]), \
                mock.patch.object(profiles, "enabled", return_value=["основной", "ЕС виза"]), \
                mock.patch.object(profiles, "switch", side_effect=switch):
            run.for_each_profile(lambda: seen.append(state["active"]), mock.Mock(dry_run=False))
        self.assertEqual(seen, ["основной", "ЕС виза"])
        self.assertEqual(state["active"], "основной")      # активный профиль вернулся

    def test_single_profile_runs_once(self):
        from aa import pipeline as run
        from aa import profiles
        seen = []
        with mock.patch.object(profiles, "active", return_value="основной"), \
                mock.patch.object(profiles, "enabled", return_value=["основной"]):
            run.for_each_profile(lambda: seen.append(1), mock.Mock(dry_run=False))
        self.assertEqual(seen, [1])


class CompanyDiscovery(TempEnv):
    def test_rank_and_triage_budget(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dc", str(core.ROOT / "scripts" / "discover_companies.py"))
        dc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dc)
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
        import importlib.util
        from datetime import date, timedelta
        spec = importlib.util.spec_from_file_location("dc", str(core.ROOT / "scripts" / "discover_companies.py"))
        dc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dc)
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
