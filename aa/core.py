"""Общие вещи: пути, конфиг, .env, логи, база SQLite, модель вакансии."""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from aa import state

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "db" / "jobs.db"
LOG_DIR = ROOT / "logs"
WORK_DIR = ROOT / "work"
SECRETS = ROOT / "secrets"
PROFILE = ROOT / "profile"

for d in (DB_PATH.parent, LOG_DIR, WORK_DIR, SECRETS):
    d.mkdir(parents=True, exist_ok=True)


def load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


def set_env(key: str, value: str) -> None:
    env = ROOT / ".env"
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    out, found = [], False
    for line in lines:
        if line.startswith(f"{key}="):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{key}={value}")
    env.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.environ[key] = value


def load_config() -> dict:
    """config.toml, поверх него режим из бота (/live, kv mode_live), поверх всего search.toml активного профиля
    (профиль может сам запретить боевой режим: [mode] live = false)."""
    with open(ROOT / "config.toml", "rb") as f:
        cfg = tomllib.load(f)
    try:
        live = kv_get(db(), "mode_live", "")
        if live in ("0", "1"):
            cfg.setdefault("mode", {})["live"] = live == "1"
    except Exception:  # noqa: BLE001 — нет базы: как в config.toml
        pass
    search = PROFILE / "search.toml"   # настройки поиска активного профиля (анкета /profile, aa/profiles/__init__.py)
    if search.exists():
        try:
            with open(search, "rb") as f:
                for table, vals in tomllib.load(f).items():
                    if isinstance(vals, dict):
                        cfg.setdefault(table, {}).update(vals)
        except (OSError, tomllib.TOMLDecodeError) as e:
            logging.getLogger("aa").warning("profile/search.toml не прочитан: %s", e)
    return cfg


# httpx на уровне INFO пишет полный адрес каждого запроса, а в адресах Telegram API есть токен бота: не пишем
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


_SECRET_PARAM = re.compile(r"(?i)(?<![\w-])(app_id|app_key|api_?key|access_?token|token|secret|password|passwd|pwd|auth|key|sig|signature)=([^&\s'\"]+)")
_SECRET_ENV = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|HASH", re.I)


def redact(text: str) -> str:
    """Убрать секреты из текста ошибки или сообщения: значения ключей в адресах (?app_key=..., token=...), токен бота
    в адресе Bot API и значения секретных переменных окружения (*TOKEN, *KEY, *SECRET, *PASSWORD, *HASH)."""
    if not text:
        return text
    text = _SECRET_PARAM.sub(lambda m: f"{m.group(1)}=***", text)
    text = re.sub(r"/bot\d+:[\w-]+", "/bot***", text)
    for k, v in os.environ.items():
        if v and len(v) >= 8 and _SECRET_ENV.search(k) and v in text:
            text = text.replace(v, "***")
    return text


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(name: str = "autoapply") -> logging.Logger:
    log = logging.getLogger("aa")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fmt = _RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.FileHandler(LOG_DIR / f"{name}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)
    return log


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Vacancy:
    id: str                      # "<source>:<external id>"
    source: str                  # hh | remotive | remoteok | wwr | himalayas | habr | linkedin | tg
    url: str
    title: str
    company: str = ""
    salary_from: float | None = None
    salary_to: float | None = None
    currency: str | None = None
    salary_period: str = "month"  # month | year | hour
    location: str = ""
    remote: bool | None = None
    description: str = ""
    posted_at: str = ""
    contact: str = ""            # для tg: @username / email / ссылка
    extra: dict = field(default_factory=dict)


SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
  id TEXT PRIMARY KEY,
  source TEXT, url TEXT, title TEXT, company TEXT,
  salary_from REAL, salary_to REAL, currency TEXT, salary_period TEXT,
  location TEXT, remote INTEGER, description TEXT, posted_at TEXT, contact TEXT,
  extra TEXT,
  found_at TEXT,
  status TEXT DEFAULT 'new',      -- значения и переходы: STATUSES ниже
  status_reason TEXT,
  score INTEGER, verdict TEXT, resume_variant TEXT, lang TEXT,
  letter TEXT, brain TEXT,
  applied_at TEXT, hh_state TEXT, hh_state_at TEXT,
  tg_message_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_vac_status ON vacancies(status);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT, finished_at TEXT, stats TEXT, errors TEXT
);
CREATE TABLE IF NOT EXISTS chat_replies (
  chat_id INTEGER, message_id INTEGER, vacancy TEXT, question TEXT,
  answer TEXT, status TEXT, created_at TEXT, tg_message_id INTEGER,
  PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  run_id INTEGER,
  category TEXT,      -- captcha | auth | rate_limit | network | telegram | llm | parse | crash | other
  severity TEXT,      -- high (блокирует отклики) | medium (деградация) | low (транзиентное)
  source TEXT,        -- hh | tg | brain | run | ...
  message TEXT,
  context TEXT,       -- traceback / доп. детали
  resolved INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_inc_ts ON incidents(ts);
CREATE INDEX IF NOT EXISTS ix_inc_cat ON incidents(category);
CREATE TABLE IF NOT EXISTS mail_replies (   -- письма работодателей и рассылки (aa/replies/inbox.py)
  key TEXT PRIMARY KEY, msgid TEXT, from_addr TEXT, subject TEXT, vacancy_id TEXT, kind TEXT,
  summary TEXT, body TEXT, answer TEXT, status TEXT, created_at TEXT, refs TEXT
);
CREATE TABLE IF NOT EXISTS jobs (   -- очередь задач: прогон этапами, формы (aa/jobs.py)
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, profile TEXT, chain INTEGER, payload TEXT,
  status TEXT, attempts INTEGER DEFAULT 0, run_after TEXT, created_at TEXT, started_at TEXT, finished_at TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS answers (   -- ответы владельца на вопросы форм; profile/answers.md — их вид (aa/answers.py)
  id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT, question TEXT, answer TEXT, day TEXT, source TEXT,
  uses INTEGER DEFAULT 0, last_used TEXT
);
CREATE TABLE IF NOT EXISTS vacancy_eval (   -- оценки вакансий другими профилями (aa/profiles)
  profile TEXT, id TEXT, status TEXT, status_reason TEXT, score INTEGER, verdict TEXT, resume_variant TEXT,
  lang TEXT, letter TEXT, brain TEXT, PRIMARY KEY (profile, id)
);
"""


def _add_column(con: sqlite3.Connection, table: str, column: str, kind: str) -> None:
    if column not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")


# Изменения схемы после первой версии: номер (PRAGMA user_version) → что сделать. Только добавлять в конец;
# каждая миграция переживает повторный запуск (базы, созданные до нумерации, уже могут её содержать).
MIGRATIONS = [
    (1, "vacancies.profile: чей поиск нашёл вакансию (aa/profiles); NULL — основной",
     lambda con: _add_column(con, "vacancies", "profile", "TEXT")),
    (2, "chat_replies.profile: профиль вакансии, по которой переписка",
     lambda con: _add_column(con, "chat_replies", "profile", "TEXT")),
]
_READY: set[str] = set()


def migrate(con: sqlite3.Connection) -> int:
    """Создать таблицы и применить недостающие миграции. Возвращает версию схемы."""
    con.executescript(SCHEMA)
    have = con.execute("PRAGMA user_version").fetchone()[0]
    for ver, _, step in MIGRATIONS:
        if ver > have:
            step(con)
            con.execute(f"PRAGMA user_version = {ver}")
            have = ver
    con.commit()
    return have


def db() -> sqlite3.Connection:
    """Соединение с базой. Схема и миграции — один раз на процесс; журнал WAL: бот, cron и формы пишут одновременно."""
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    key = str(DB_PATH)
    if key not in _READY:
        con.execute("PRAGMA journal_mode=WAL")
        migrate(con)
        _READY.add(key)
    return con


_UNKNOWN_KV: set[str] = set()


def _check_key(k: str) -> None:
    """Ключ из реестра aa/state.py; неизвестный — один раз в журнал (тест ловит такие в коде заранее)."""
    if not state.known(k) and state.prefix(k) not in _UNKNOWN_KV:
        _UNKNOWN_KV.add(state.prefix(k))
        logging.getLogger("aa").warning("kv: ключа %s нет в aa/state.py", state.prefix(k))


def kv_get(con: sqlite3.Connection, k: str, default: str | None = None) -> str | None:
    _check_key(k)
    row = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def kv_set(con: sqlite3.Connection, k: str, v: str) -> None:
    _check_key(k)
    con.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    con.commit()


# Статусы вакансии (vacancies.status). Обычный путь: new → ready → scored → applied (hh, бот сам)
# или → queued → done (владелец: форма в Chrome, ЛС, почта); tg_auto → tg_sending → applied (сообщение рекрутёру с
# аккаунта владельца), mail_auto → mail_sending → applied (письмо работодателю). Отсев: filtered (предфильтр или
# «найдена другим профилем»), rejected (ИИ, дубль), skipped (владелец или проверка очереди убрали).
STATUSES = {
    "new": "найдена, ждёт предфильтра",
    "filtered": "отсеяна предфильтром или найдена другим профилем",
    "ready": "прошла предфильтр, ждёт ИИ-оценки",
    "scored": "одобрена ИИ, ждёт отклика",
    "rejected": "отклонена ИИ или дубль",
    "queued": "в очереди владельца: форма, ЛС, почта",
    "tg_auto": "в очереди на сообщение рекрутёру в Telegram",
    "tg_sending": "сообщение рекрутёру отправляется",
    "mail_auto": "в очереди на письмо работодателю",
    "mail_sending": "письмо работодателю отправляется",
    "applied": "отклик отправлен ботом",
    "done": "отклик отправлен владельцем",
    "skipped": "убрана из очереди",
}
EVALUATING = ("new", "filtered", "rejected", "scored", "ready", "queued")   # оценка или её ожидание, ещё не действие
APPROVED = ("scored", "queued", "applied", "tg_auto", "tg_sending", "mail_auto", "mail_sending", "done")   # прошли оценку
WAITING = ("queued", "scored", "tg_auto", "mail_auto")   # ждут отклика
SENT = ("applied", "done")   # отклик ушёл


def sql_in(statuses: tuple[str, ...]) -> str:
    """('a','b') для «status IN ...» в запросе. Значения только из STATUSES."""
    assert all(x in STATUSES for x in statuses), statuses
    return "(" + ",".join(f"'{x}'" for x in statuses) + ")"


def set_status(con: sqlite3.Connection, vid: str, status: str, reason: str = "", **fields) -> None:
    if status not in STATUSES:
        raise ValueError(f"неизвестный статус вакансии: {status}")
    sets = ["status=?", "status_reason=?"] + [f"{k}=?" for k in fields]
    con.execute(f"UPDATE vacancies SET {', '.join(sets)} WHERE id=?", [status, reason, *fields.values(), vid])
    con.commit()


# Классификация инцидентов: (category, severity). Порядок важен — первый совпавший маркер выигрывает.
# severity: high = блокирует отклики, medium = деградация качества/объёма, low = транзиентное.
_INCIDENT_RULES = [
    ("captcha",    "high",   ["капч", "captcha", "eoferror"]),
    ("auth",       "high",   ["нет авторизац", "авторизац", "unauthorized", "forbidden", " 401", " 403",
                              "token", "login", "не выполнен вход"]),
    ("rate_limit", "medium", ["лимит отклик", "rate limit", "ratelimit", " 429", "too many", "quota"]),
    ("telegram",   "low",    ["telegram", "getupdates", "409", "bad gateway", "conflict: terminated"]),
    ("llm",        "medium", ["ии-оценк", "ии-ответ", "brain", "anthropic", "openai", "claude", "llm"]),
    ("network",    "low",    ["timeout", "timed out", "connection", "getaddrinfo", "502", "503", "504",
                              "ssl", "readtimeout", "max retries", "proxy"]),
    ("parse",      "medium", ["0 вакансий", "источник сломал", "keyerror", "jsondecode", "parse", "selector",
                              "индекс", "not found", "none"]),
    ("crash",      "high",   ["сбой запуск", "traceback", "unhandled"]),
]


def classify_incident(text: str) -> tuple[str, str]:
    """Грубая категоризация текста ошибки для накопления статистики инцидентов."""
    low = (text or "").lower()
    for category, severity, markers in _INCIDENT_RULES:
        if any(m in low for m in markers):
            return category, severity
    return "other", "medium"


def log_incident(con: sqlite3.Connection, message: str, *, source: str = "run",
                 run_id: int | None = None, context: str | None = None,
                 category: str | None = None, severity: str | None = None) -> None:
    """Пишет структурированный инцидент. Источник можно вынести из префикса 'hh: ...'."""
    msg = (message or "").strip()
    if not msg:
        return
    if source == "run" and ":" in msg:
        head = msg.split(":", 1)[0].strip().lower()
        if 1 <= len(head) <= 12 and " " not in head:
            source = head
    if category is None:
        category, auto_sev = classify_incident(msg)
        severity = severity or auto_sev
    con.execute(
        "INSERT INTO incidents(ts, run_id, category, severity, source, message, context) "
        "VALUES(?,?,?,?,?,?,?)",
        (now_iso(), run_id, category, severity or "medium", source, msg[:500],
         (context or "")[:4000] or None),
    )
    con.commit()


def in_work_hours(cfg: dict, key: str = "work_hours_msk") -> bool:
    """Часы по Москве из [schedule]: work_hours_msk (отклики, "10-19") или chat_hours_msk (ответы HR, "9-21")."""
    from datetime import timedelta
    sched = cfg.get("schedule", {})
    start, end = (int(x) for x in sched.get(key, sched.get("work_hours_msk", "10-19")).split("-"))
    hour = datetime.now(timezone(timedelta(hours=3))).hour
    return start <= hour < end


def pid_alive(pid: str) -> bool:
    """Lock от упавшего процесса (обрыв сети, сон ноутбука) не должен блокировать следующие прогоны."""
    try:
        pid_i = int(pid)
    except ValueError:
        return False
    if os.name == "nt":
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid_i}", "/NH"], capture_output=True, text=True, errors="replace").stdout
        return str(pid_i) in out
    try:
        os.kill(pid_i, 0)
        return True
    except OSError:
        return False
