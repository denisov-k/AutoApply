"""Каталоги переводов интерфейса: перевод недостающих строк моделью (locales/<язык>.json)."""
from __future__ import annotations
import json
from aa import i18n, llm
from aa import prompts


def build(code: str, model: str | None = None, progress=None) -> tuple[int, int]:
    """Перевести недостающие шаблоны на язык code. Возвращает (переведено, не удалось)."""
    if code == "ru" or code not in i18n.LANGS:
        return 0, 0
    with i18n.catalog_lock:
        cat = dict(i18n.catalog(code))
        todo = [m for m in i18n.msgids() if m not in cat]
        done = failed = 0
        for start in range(0, len(todo), i18n.BATCH):
            part = todo[start:start + i18n.BATCH]
            payload = json.dumps({str(i): s for i, s in enumerate(part)}, ensure_ascii=False, indent=0)
            r = llm.run(prompts.load("i18n_translate").format(lang_name=i18n.LANGS[code], lang=code, payload=payload), f"i18n_{code}",
                        timeout=900, model=model, check=False)
            try:
                res = llm.extract_json(r.text) if r.ok else {}
            except Exception:  # noqa: BLE001 — кривой ответ: строки пачки считаются непереведёнными
                res = {}
            for i, s in enumerate(part):
                t = res.get(str(i)) if isinstance(res, dict) else None
                if isinstance(t, str) and t.strip() and i18n.placeholders_ok(s, t):
                    cat[s] = t
                    done += 1
                else:
                    failed += 1
            i18n.LOCAL_DIR.mkdir(parents=True, exist_ok=True)
            (i18n.LOCAL_DIR / f"{code}.json").write_text(json.dumps(dict(sorted(cat.items())), ensure_ascii=False, indent=1),
                                                    encoding="utf-8")
            if progress:
                progress(start + len(part), len(todo))
        return done, failed
