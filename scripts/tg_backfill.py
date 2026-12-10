"""Дозаполнить способ отклика у Telegram-вакансий в очереди: перечитать посты новым разбором.
Посты-дайджесты снимаются с очереди, их вакансии добавляются отдельными строками (status=new)."""
import json
import sys
import time

sys.path.insert(0, "/app")
import httpx  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

from aa import boards  # noqa: E402
from aa.core import apply_route, db, load_env, set_status, upsert_vacancy  # noqa: E402

DRY = "--dry-run" in sys.argv
load_env()
con = db()
rows = con.execute("SELECT rowid,* FROM vacancies WHERE source='tg' AND status='queued' ORDER BY score DESC").fetchall()
c = httpx.Client(headers={"User-Agent": boards.UA}, timeout=30, follow_redirects=True)
added = 0
for r in rows:
    post = r["id"][3:]
    ch, pid = post.rsplit("/", 1)
    html_ = c.get(f"https://t.me/s/{ch}?before={int(pid) + 1}").text
    p = BeautifulSoup(html_, "html.parser").select_one(f'div.tgme_widget_message[data-post="{post}"]')
    if not p:
        print(r["score"], post, "-> пост не найден")
        continue
    t = p.select_one("time[datetime]")
    vs = boards.tg_parse_post(p, ch, t.get("datetime", "") if t else "")
    if len(vs) > 1 or (vs and vs[0].extra.get("digest")):
        print(r["score"], post, f"-> ДАЙДЖЕСТ, вакансий: {len(vs)}")
        for v in vs:
            print("      ", v.title[:60], "|", v.url[:70])
        if not DRY:
            for v in vs:
                added += upsert_vacancy(con, v)
            set_status(con, r["id"], "rejected", "дайджест: разобран на отдельные вакансии")
            con.commit()
    elif vs:
        extra = json.loads(r["extra"] or "{}")
        if vs[0].extra.get("apply_url"):
            extra["apply_url"] = vs[0].extra["apply_url"]
        if not DRY:
            con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), r["id"]))
            con.commit()
        row = dict(r)
        row["extra"] = json.dumps(extra, ensure_ascii=False)
        print(r["score"], post, "->", apply_route(row), "|", extra.get("apply_url", "")[:80])
    else:
        print(r["score"], post, "-> не разобран")
    time.sleep(1)
print("добавлено из дайджестов:", added)
