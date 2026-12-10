"""Довести новые Telegram-вакансии (из дайджестов) до очереди: предфильтр, описание со страницы, оценка."""
import sys

sys.path.insert(0, "/app")
import run  # noqa: E402
from aa.core import apply_route, db, load_config, load_env  # noqa: E402

load_env()
cfg = load_config()
stats, errors = {}, []
run.prefilter_and_enrich(cfg, stats, None)
print("prefilter:", stats)
run.score(cfg, stats, errors)
print("score:", stats, errors)
con = db()
con.execute("UPDATE vacancies SET status='queued' WHERE status='scored' AND source='tg'")
con.commit()
for r in con.execute("SELECT rowid,* FROM vacancies WHERE source='tg' AND id LIKE '%#%' ORDER BY status, score DESC"):
    print(r["status"], r["score"], "|", (r["title"] or "")[:50], "|", (r["status_reason"] or "")[:40], "|",
          apply_route(r) if r["status"] == "queued" else "", "|", r["url"][:60])
