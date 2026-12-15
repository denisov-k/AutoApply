"""Очередь задач (aa/jobs.py): прогон цепочкой этапов по порядку, общий счёт цепочки, повтор упавшего этапа,
продолжение после рестарта, блокировка деплоя только на небезопасных этапах."""
import json
from unittest import mock

from base import TempEnv

from aa import core, jobs


class Jobs(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()
        self.seen = []
        self.patches = [mock.patch.object(jobs, "CRITICAL", self.tmp / "critical.lock"),
                        mock.patch.object(jobs, "ALIVE", self.tmp / "worker.pid"),
                        mock.patch.object(jobs, "DRAIN", self.tmp / "drain.pid"),
                        mock.patch.object(jobs, "IDLE_SLEEP", 0)]
        fakes = {k: jobs.Kind(self.fake(k), v.safe) for k, v in jobs.KINDS.items()}
        self.patches.append(mock.patch.dict(jobs.KINDS, fakes))
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        super().tearDown()

    def fake(self, name):
        def fn(c):
            self.seen.append((name, c.payload.get("source"), self.critical()))
            if name == "collect":
                c.stats.setdefault("new", {})[c.payload["source"]] = 1
            if name == "report":
                c.stats["reported_new"] = sum(c.stats.get("new", {}).values())
        return fn

    def critical(self):
        return (self.tmp / "critical.lock").exists()

    def test_chain_in_order_with_shared_stats(self):
        chains = jobs.plan_run(self.con, sources=["hh", "tg"])
        self.assertEqual(len(chains), 1)
        self.assertTrue(jobs.run_started(self.con))
        self.assertTrue(jobs.busy(self.con))
        jobs.drain()
        order = [n for n, _, _ in self.seen]
        self.assertEqual(order, ["run_start", "collect", "collect", "prefilter", "score", "act", "crossmatch",
                                 "push_queue", "hh_chats", "send", "track", "misc", "report", "digest"])
        stats = json.loads(self.con.execute("SELECT stats FROM runs WHERE id=?", (chains[0],)).fetchone()[0])
        self.assertEqual(stats["reported_new"], 2)                           # счёт собран через все этапы
        self.assertFalse(jobs.run_started(self.con))
        crit = {n: c for n, _, c in self.seen}
        self.assertTrue(crit["act"] and crit["send"])                          # отправки держат деплой
        self.assertFalse(crit["collect"] or crit["score"])                     # сбор и оценку можно прервать
        self.assertFalse(self.critical())

    def test_collect_only(self):
        jobs.plan_run(self.con, sources=["tg"], full=False)
        jobs.drain()
        self.assertEqual([n for n, _, _ in self.seen], ["run_start", "collect", "report", "digest"])

    def test_failed_stage_retried_before_next_then_reported(self):
        calls = []

        def boom(c):
            calls.append(1)
            raise RuntimeError("сеть")
        jobs.KINDS["prefilter"] = jobs.Kind(boom, True)
        chain = jobs.plan_run(self.con, sources=["tg"])[0]
        job = jobs._claim(self.con)                      # run_start
        jobs.run_one(self.con, job)
        jobs.run_one(self.con, jobs._claim(self.con))    # collect
        jobs.run_one(self.con, jobs._claim(self.con))    # prefilter: упал, повтор через 2 минуты
        self.assertIsNone(jobs._claim(self.con))         # score той же цепочки ждёт повтора, а не обгоняет
        self.con.execute("UPDATE jobs SET run_after='2000-01-01' WHERE status='queued' AND kind='prefilter'")
        self.con.commit()
        jobs.drain()
        self.assertEqual(len(calls), 2)                  # второй провал: дальше без него
        self.assertIn("score", [n for n, _, _ in self.seen])
        errors = json.loads(self.con.execute("SELECT errors FROM runs WHERE id=?", (chain,)).fetchone()[0])
        self.assertTrue(any("этап prefilter" in e for e in errors))

    def test_interrupted_job_resumes_after_restart(self):
        jobs.plan_run(self.con, sources=["tg"])
        jobs.run_one(self.con, jobs._claim(self.con))
        job = jobs._claim(self.con)                      # collect взят и прерван рестартом
        self.assertEqual(job["kind"], "collect")
        (self.tmp / "critical.lock").write_text("1")     # остался от упавшего процесса
        self.assertEqual(jobs.recover(self.con), 1)
        self.assertFalse(self.critical())
        self.seen.clear()
        jobs.drain()
        self.assertEqual([n for n, _, _ in self.seen][0], "collect")   # с того же этапа

    def test_submit_runs_inline_without_worker(self):
        jobs.plan_each_profile(self.con, "check_queue")
        self.assertEqual(jobs.submit(), "inline")
        self.assertEqual([n for n, _, _ in self.seen], ["check_queue"])
        (self.tmp / "worker.pid").write_text(str(__import__("os").getpid()))
        jobs.plan_each_profile(self.con, "forms")
        self.assertEqual(jobs.submit(), "worker")        # обработчик жив: возьмёт сам
        self.assertEqual(len(self.seen), 1)

    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValueError):
            jobs.enqueue(self.con, "nope")
