"""Профили поиска: переключение, оценки по профилям, анкета поиска, подписки."""
import json
import os
import re
import tomllib
from unittest import mock

from base import TempEnv

from aa import core, profiles
from aa import vacancies
from aa.core import Vacancy
class Profiles(TempEnv):
    def setUp(self):
        super().setUp()
        prof = self.tmp / "profile"
        (prof / "criteria.md").write_text("IT", encoding="utf-8")
        (prof / "facts.md").write_text("facts", encoding="utf-8")
        self._patches += [mock.patch.object(profiles, "PROFILE", prof), mock.patch.object(profiles, "STORE", prof / "profiles"),
                          mock.patch.object(profiles, "ROOT", self.tmp)]   # не смотреть на настоящий run.lock
        for p in self._patches[-3:]:
            p.start()
        self.prof = prof

    def test_write_search_is_valid_toml(self):
        profiles.write_search({"queries_ru": ["Тимлид"], "queries": ["greenhouse worker"],
                               "title_include": r"\bkas|oogst", "title_exclude": "manager"}, ["NL", "KZ"])
        d = tomllib.loads((self.prof / "search.toml").read_text(encoding="utf-8"))
        self.assertEqual(d["filters"]["title_include"], r"\bkas|oogst")
        self.assertTrue(re.compile(d["filters"]["title_include"]).search("kassenmedewerker"))
        self.assertEqual(d["hh"]["kz_queries"], ["Тимлид"])
        self.assertEqual(d["salary"]["countries"], ["NL", "KZ"])
        self.assertEqual(d["telegram"]["channels_file"], "profile/channels.txt")
        self.assertEqual(d["boards"]["companies_file"], "profile/companies.txt")
        self.assertTrue((self.prof / "channels.txt").read_text(encoding="utf-8").startswith("#"))   # пустой список
        self.assertTrue((self.prof / "companies.txt").exists())

    def test_create_and_switch(self):
        self.assertEqual(profiles.create("сезонная"), "")
        (self.prof / "criteria.md").write_text("FARM", encoding="utf-8")
        (self.prof / "search.toml").write_text("[filters]\ntitle_include = \"farm\"\n", encoding="utf-8")
        (self.prof / "channels.txt").write_text("farm_jobs_nl\n", encoding="utf-8")
        self.assertEqual(profiles.switch("основной"), "")
        self.assertFalse((self.prof / "channels.txt").exists())   # у основного профиля каналы из config.toml
        self.assertEqual((self.prof / "criteria.md").read_text(encoding="utf-8"), "IT")
        self.assertFalse((self.prof / "search.toml").exists())
        self.assertEqual(profiles.switch("сезонная"), "")
        self.assertEqual((self.prof / "criteria.md").read_text(encoding="utf-8"), "FARM")
        self.assertTrue((self.prof / "search.toml").exists())
        self.assertIn("20", profiles.create("x" * 25))


class ProfileSearchCheck(TempEnv):
    def test_check_search(self):
        from aa.bot.profile_wizard import _check_search
        ok, note = _check_search({"title_include": "kas|oogst", "examples": ["Kasmedewerker", "Oogstmedewerker"]})
        self.assertEqual((ok["title_include"], note), ("kas|oogst", ""))
        bad, note = _check_search({"title_include": "kas", "examples": ["Oogstmedewerker"]})
        self.assertEqual(bad["title_include"], ".")
        self.assertTrue(note)
        broken, note = _check_search({"title_include": "(", "examples": []})
        self.assertEqual(broken["title_include"], ".")


class ProfileEvals(TempEnv):
    def setUp(self):
        super().setUp()
        prof = self.tmp / "profile"
        (prof / "criteria.md").write_text("IT", encoding="utf-8")
        for p in (mock.patch.object(profiles, "PROFILE", prof), mock.patch.object(profiles, "STORE", prof / "profiles"),
                  mock.patch.object(profiles, "ROOT", self.tmp)):
            p.start()
            self._patches.append(p)
        con = core.db()
        for i, (st, score) in enumerate((("rejected", 20), ("queued", 75), ("applied", 80), ("filtered", None))):
            vacancies.upsert_vacancy(con, Vacancy(id=f"v:{i}", source="ats", url="u", title=f"t{i}"))
            con.execute("UPDATE vacancies SET status=?, score=?, letter=? WHERE id=?", (st, score, f"письмо {i}", f"v:{i}"))
        con.commit()

    def state(self):
        return {r["id"]: (r["status"], r["score"]) for r in core.db().execute("SELECT id, status, score FROM vacancies")}

    def test_each_profile_keeps_its_evaluation(self):
        con = core.db()
        core.kv_set(con, "alert_suggestions", '[{"url": "https://it.example"}]')
        self.assertEqual(profiles.create("сезонная"), "")
        st = self.state()
        self.assertEqual(st["v:0"], ("filtered", None))   # чужие вакансии новый профиль не переоценивает
        self.assertEqual(st["v:1"], ("filtered", None))
        self.assertEqual(st["v:2"], ("applied", 80))      # действие общее, не трогается
        self.assertEqual(core.kv_get(con, "profile_requeued"), "0")
        self.assertTrue(vacancies.upsert_vacancy(con, Vacancy(id="v:0", source="ats", url="u", title="t0")))   # нашёл сам
        con.commit()
        self.assertEqual(self.state()["v:0"], ("new", None))
        self.assertEqual(core.kv_get(con, "alert_suggestions"), "")   # рассылки свои у профиля
        con.execute("UPDATE vacancies SET status='rejected', score=10 WHERE id='v:1'")   # новый профиль оценил
        con.commit()
        self.assertEqual(profiles.switch("основной"), "")
        st = self.state()
        self.assertEqual(st["v:1"], ("queued", 75))     # у основного вернулась его оценка
        self.assertEqual(st["v:0"], ("rejected", 20))
        self.assertIn("it.example", core.kv_get(con, "alert_suggestions"))
        self.assertEqual(profiles.switch("сезонная"), "")
        self.assertEqual(self.state()["v:1"], ("rejected", 10))

    def test_stats_per_profile(self):
        from aa.report import stats_text
        con = core.db()
        self.assertEqual(profiles.create("сезонная"), "")
        self.assertTrue(vacancies.upsert_vacancy(con, Vacancy(id="s:1", source="ats", url="u", title="Picker")))
        self.assertTrue(vacancies.upsert_vacancy(con, Vacancy(id="v:0", source="ats", url="u", title="t0")))   # забрал себе
        con.commit()
        mine = dict(con.execute("SELECT id, profile FROM vacancies"))
        self.assertEqual((mine["s:1"], mine["v:0"], mine["v:1"]), ("сезонная", "сезонная", "основной"))
        text = stats_text(con)
        self.assertIn("«сезонная»", text)
        self.assertRegex(text, r"Итого\s+2\s")   # только найденные этим профилем
        self.assertEqual(profiles.switch("основной"), "")
        self.assertNotRegex(stats_text(con), r"Итого\s+2\s")

    def test_no_switch_during_run(self):
        from aa import jobs
        jobs.plan_run(core.db(), sources=["tg"])                          # прогон в очереди задач
        self.assertIn("идёт поиск", profiles.create("другой"))


class Subscribe(TempEnv):
    def test_flow_without_consent_and_with(self):
        from aa.apply import subscribe
        con = core.db()
        core.kv_set(con, "alert_suggestions", json.dumps([{"name": "Uitzendbureau.nl", "url": "https://www.uitzendbureau.nl"},
                                                           {"name": "Indeed", "url": "https://nl.indeed.com/x"}]))
        with mock.patch.dict(os.environ, {"SMTP_USER": "me@example.com"}), \
                mock.patch.object(subscribe, "subscribe_one", side_effect=[{"status": "confirm_pending", "sender_hint": "uitzendbureau.nl"},
                                                                            {"status": "account", "reason": "вход"}]) as one, \
                mock.patch("aa.telegram.send"), mock.patch("aa.apply.webforms.LOCK", self.tmp / "forms.lock"):
            self.assertEqual(subscribe.tick({"mode": {"live": False}}), [])   # без согласия ничего
            one.assert_not_called()
            subscribe.set_consent(True, con)
            res = subscribe.tick({"mode": {"live": False}})
        self.assertEqual([r["status"] for r in res], ["confirm_pending", "account"])
        self.assertEqual(subscribe.pending(con), [])                        # повторно не пробует
        data = subscribe.subs(con)
        self.assertEqual(data["uitzendbureau.nl"]["status"], "confirm_pending")

    def test_confirm_link(self):
        from aa.apply import subscribe
        import httpx
        con = core.db()
        core.kv_set(con, "alert_subs", json.dumps({"uitzendbureau.nl": {"status": "confirm_pending", "sender": "uitzendbureau.nl"}}))
        links = [("Bevestig je e-mailadres", "https://www.uitzendbureau.nl/alert/confirm?t=1"), ("Afmelden", "https://x/unsub")]
        with mock.patch.object(httpx, "get", return_value=httpx.Response(200)) as get, mock.patch("aa.telegram.send"):
            self.assertTrue(subscribe.confirm_from_mail(con, "mail.uitzendbureau.nl", "Bevestig je vacature alert", links))
        self.assertIn("confirm", get.call_args[0][0])
        self.assertEqual(subscribe.subs(con)["uitzendbureau.nl"]["status"], "confirmed")
        self.assertFalse(subscribe.confirm_from_mail(con, "other.nl", "Bevestig", links))   # не ждём от этого сайта
