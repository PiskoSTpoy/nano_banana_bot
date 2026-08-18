"""SQLite: выбранная организация и API-ключ пользователя + журнал расходов."""
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB = Path(__file__).resolve().parent / "storage" / "bot.db"


@contextmanager
def _conn():
    """Соединение с коммитом и обязательным закрытием (иначе файл БД остаётся заблокирован)."""
    DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init() -> None:
    with _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS users("
                  "user_id INTEGER PRIMARY KEY, org TEXT, api_key TEXT)")
        try:
            c.execute("ALTER TABLE users ADD COLUMN api_key TEXT")
        except sqlite3.OperationalError:
            pass  # колонка уже есть
        c.execute(
            """CREATE TABLE IF NOT EXISTS usage(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER, user_id INTEGER, org TEXT, model TEXT,
                in_tokens INTEGER, out_tokens INTEGER, cost REAL, ok INTEGER)"""
        )


def _ensure_user(c: sqlite3.Connection, user_id: int) -> None:
    c.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))


def get_org(user_id: int) -> str | None:
    with _conn() as c:
        row = c.execute("SELECT org FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row else None


def set_org(user_id: int, org: str | None) -> None:
    with _conn() as c:
        _ensure_user(c, user_id)
        c.execute("UPDATE users SET org=? WHERE user_id=?", (org, user_id))


def get_key(user_id: int) -> str | None:
    with _conn() as c:
        row = c.execute("SELECT api_key FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row and row[0] else None


def set_key(user_id: int, api_key: str | None) -> None:
    with _conn() as c:
        _ensure_user(c, user_id)
        c.execute("UPDATE users SET api_key=? WHERE user_id=?", (api_key, user_id))


def log_usage(user_id: int, org: str, model: str,
              in_tokens: int, out_tokens: int, cost: float, ok: bool) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO usage(ts, user_id, org, model, in_tokens, out_tokens, cost, ok) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (int(time.time()), user_id, org, model, in_tokens, out_tokens, cost, int(ok)),
        )


def stats(user_id: int, org: str | None = None) -> tuple[int, int, float]:
    """(успешных, всего, стоимость $) по пользователю, опционально по его орге."""
    q = ("SELECT COALESCE(SUM(ok),0), COUNT(*), COALESCE(SUM(cost),0) "
         "FROM usage WHERE user_id=?")
    args: list = [user_id]
    if org:
        q += " AND org=?"
        args.append(org)
    with _conn() as c:
        row = c.execute(q, args).fetchone()
    return int(row[0]), int(row[1]), float(row[2])
