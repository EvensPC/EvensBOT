import logging
import os
import sqlite3
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

DATABASE_URL = os.getenv("DATABASE_URL", "")
GOOGLE_SHEETS_ID = os.getenv("GOOGLE_SHEETS_ID", "").strip()
GOOGLE_SHEETS_TAB = (os.getenv("GOOGLE_SHEETS_TAB", "") or "users").strip()
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "").strip()

DB_ERROR = ""
STORAGE = ""  # "google" | "postgresql" | "sqlite"


class _SqliteBackend:
    def __init__(self):
        self._lock = threading.Lock()
        self._conn = None
        self._path = Path(__file__).parent / "data" / "bot.db"

    def conn(self):
        if self._conn is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    role TEXT NOT NULL DEFAULT 'buyer',
                    opt_requested INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            self._conn.commit()
        return self._conn

    def execute(self, sql: str, params: tuple = ()):
        with self._lock:
            cur = self.conn().execute(sql, params)
            self.conn().commit()
            return cur


class _PostgresBackend:
    def __init__(self, url: str):
        self._url = url
        self._conn = None
        self._connect()

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        # dict_row обязателен: код дальше работает со строками как со словарями.
        self._conn = psycopg.connect(self._url, row_factory=dict_row)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                role TEXT NOT NULL DEFAULT 'buyer',
                opt_requested INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.commit()

    def _run(self, sql: str, params: tuple):
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur

    def execute(self, sql: str, params: tuple = ()):
        def _map(value):
            if value is True or value == 1:
                return 1
            if value is False or value == 0:
                return 0
            return value

        original_sql = sql
        sql = sql.replace("?", "%s")
        mapped = tuple(_map(p) for p in params)
        try:
            return self._run(sql, mapped)
        except Exception as e:
            # База могла перезапуститься — пробуем переподключиться.
            logger.warning("PostgreSQL: ошибка запроса (%s), пробую переподключиться…", e)
            try:
                self._conn.close()
            except Exception:
                pass
            try:
                self._connect()
                return self._run(sql, mapped)
            except Exception as e2:
                # База недоступна (например, бесплатный Postgres на Render истёк).
                # Чтобы бот продолжал работать, временно переходим на SQLite.
                _switch_to_sqlite(f"{type(e).__name__}: {e2}")
                return _sqlite_backend.execute(original_sql, params)


class _SqlStorage:
    """Пользователи в SQL-базе (SQLite или PostgreSQL)."""

    def __init__(self, backend):
        self.b = backend

    def get_user(self, user_id: int) -> dict | None:
        row = self.b.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return _row_to_dict(row)

    def user_ids(self) -> set[int]:
        rows = self.b.execute("SELECT user_id FROM users").fetchall()
        return {int(row["user_id"]) for row in rows}

    def all_users(self) -> list[dict]:
        rows = self.b.execute("SELECT * FROM users ORDER BY user_id").fetchall()
        return [_row_to_dict(row) for row in rows]

    def upsert_user(self, user_id: int, username: str, full_name: str) -> dict:
        self.b.execute(
            """
            INSERT INTO users (user_id, username, full_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username = excluded.username,
                                               full_name = excluded.full_name
            """,
            (user_id, username, full_name),
        )
        row = self.get_user(user_id)
        return dict(row) if row is not None else {
            "user_id": user_id,
            "username": username,
            "full_name": full_name,
            "role": "buyer",
            "opt_requested": 0,
        }

    def set_role(self, user_id: int, role: str):
        self.b.execute(
            "UPDATE users SET role = ?, opt_requested = 0 WHERE user_id = ?", (role, user_id)
        )

    def request_opt(self, user_id: int):
        self.b.execute("UPDATE users SET opt_requested = 1 WHERE user_id = ?", (user_id,))

    def clear_opt_request(self, user_id: int):
        self.b.execute("UPDATE users SET opt_requested = 0 WHERE user_id = ?", (user_id,))

    def pending_requests(self) -> list[dict]:
        rows = self.b.execute(
            "SELECT * FROM users WHERE opt_requested = 1 AND role != 'wholesaler' ORDER BY user_id"
        ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def wholesalers(self) -> list[dict]:
        rows = self.b.execute(
            "SELECT * FROM users WHERE role = 'wholesaler' ORDER BY user_id"
        ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def users_count(self) -> int:
        row = self.b.execute("SELECT COUNT(*) AS c FROM users").fetchone()
        return int(row["c"]) if row is not None else 0


def _row_to_dict(row) -> dict | None:
    if row is None:
        return None
    row = dict(row)
    row["opt_requested"] = 1 if row.get("opt_requested") else 0
    return row


_sqlite_backend = _SqliteBackend()


def _switch_to_sqlite(reason: str):
    """Внешнее хранилище недоступно — переключаемся на SQLite, чтобы бот не «завис»."""
    global _storage, DB_ERROR, STORAGE
    DB_ERROR = reason
    STORAGE = "sqlite"
    _storage = _SqlStorage(_sqlite_backend)
    logger.error(
        "Хранилище недоступно (%s). Переключаюсь на SQLite — роли оптовиков будут "
        "сбрасываться при рестарте (список из wholesalers.txt продолжит работать).",
        reason,
    )


_storage = None

if GOOGLE_SHEETS_ID:
    try:
        from sheets_store import SheetsStore

        _storage = SheetsStore(
            GOOGLE_SHEETS_ID,
            GOOGLE_SHEETS_TAB,
            GOOGLE_CREDENTIALS_JSON,
            GOOGLE_CREDENTIALS_FILE,
        )
        STORAGE = "google"
    except Exception as e:
        DB_ERROR = f"{type(e).__name__}: {e}"
        logger.error("Не удалось подключиться к Google Таблице (%s).", DB_ERROR)
elif DATABASE_URL:
    try:
        _storage = _SqlStorage(_PostgresBackend(DATABASE_URL))
        STORAGE = "postgresql"
    except Exception as e:  # бот должен запуститься даже при недоступной БД
        DB_ERROR = f"{type(e).__name__}: {e}"
        logger.error(
            "Не удалось подключиться к PostgreSQL (%s). Работаю на SQLite — "
            "роли оптовиков будут сбрасываться при рестарте.",
            DB_ERROR,
        )

if _storage is None:
    _storage = _SqlStorage(_sqlite_backend)
    STORAGE = "sqlite"


def _call(method: str, *args):
    """Вызов метода хранилища; при сбое переключаемся на SQLite и повторяем."""
    try:
        return getattr(_storage, method)(*args)
    except Exception as e:
        logger.exception("Ошибка хранилища %s.%s: %s", STORAGE, method, e)
        _switch_to_sqlite(f"{type(e).__name__}: {e}")
        return getattr(_storage, method)(*args)


# ---------------- Пользователи ----------------

def get_user(user_id: int) -> dict | None:
    return _call("get_user", user_id)


def upsert_user(user_id: int, username: str, full_name: str) -> dict:
    return _call("upsert_user", user_id, username, full_name)


def set_role(user_id: int, role: str):
    return _call("set_role", user_id, role)


def request_opt(user_id: int):
    return _call("request_opt", user_id)


def clear_opt_request(user_id: int):
    return _call("clear_opt_request", user_id)


def pending_requests() -> list[dict]:
    return _call("pending_requests")


def wholesalers() -> list[dict]:
    return _call("wholesalers")


def users_count() -> int:
    return _call("users_count")


def user_ids() -> set[int]:
    return _call("user_ids")


def all_users() -> list[dict]:
    return _call("all_users")


# ---------------- Файл оптовиков ----------------

def read_wholesaler_ids(path: str) -> set[int]:
    """Читает файл с ID оптовиков (по одному на строку, # — комментарий)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            ids = set()
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    ids.add(int(line))
                except ValueError:
                    continue
        return ids
    except FileNotFoundError:
        return set()


def wholesaler_file_report(path: str) -> dict:
    """Сводка по файлу оптовиков: сколько ID в файле и сколько из них уже есть в базе."""
    ids = read_wholesaler_ids(path)
    known = len(ids & user_ids()) if ids else 0
    return {"total": len(ids), "known": known, "missing": len(ids) - known}


def sync_wholesalers_from_file(path: str) -> list[int]:
    """Выдаёт роль тем, кто есть в базе и указан в файле. Возвращает выданные ID."""
    ids = read_wholesaler_ids(path)
    if not ids:
        return []
    users = {u["user_id"]: u for u in all_users()}
    granted = []
    for user_id in ids:
        user = users.get(user_id)
        if user is not None and user["role"] != "wholesaler":
            set_role(user_id, "wholesaler")
            granted.append(user_id)
    return granted
