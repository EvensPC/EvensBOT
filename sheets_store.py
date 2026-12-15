"""Хранилище пользователей в Google Таблице (вместо базы данных).

Лист (по умолчанию `users`) имеет колонки:
    A: user_id   B: username   C: full_name   D: role   E: opt_requested

Доступ идёт через сервисный аккаунт Google (JSON-ключ). Таблицу нужно
расшарить на e-mail этого аккаунта с правами «Редактор».
"""

import json
import logging
import threading
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HEADER = ["user_id", "username", "full_name", "role", "opt_requested"]


class SheetsStore:
    def __init__(
        self,
        spreadsheet_id: str,
        tab: str = "users",
        credentials_json: str = "",
        credentials_file: str = "",
    ):
        self._id = spreadsheet_id
        self._tab = tab or "users"
        self._lock = threading.Lock()
        self._rows: dict[int, dict] = {}
        self._row_numbers: dict[int, int] = {}
        self._creds = self._load_credentials(credentials_json, credentials_file)
        self._ensure_header()

    # ---------- авторизация ----------

    @staticmethod
    def _load_credentials(raw_json: str, path: str):
        from google.oauth2 import service_account

        if raw_json:
            info = json.loads(raw_json)
            # В переменных окружения Render переводы строк часто остаются как "\n".
            key = info.get("private_key", "")
            if "\\n" in key:
                info["private_key"] = key.replace("\\n", "\n")
        elif path:
            with open(path, "r", encoding="utf-8") as fh:
                info = json.load(fh)
        else:
            raise RuntimeError(
                "не заданы GOOGLE_CREDENTIALS_JSON или GOOGLE_CREDENTIALS_FILE"
            )
        return service_account.Credentials.from_service_account_info(info, scopes=SCOPES)

    def _headers(self) -> dict:
        if not self._creds.valid:
            from google.auth.transport.requests import Request

            self._creds.refresh(Request())
        return {"Authorization": f"Bearer {self._creds.token}"}

    # ---------- низкоуровневые запросы ----------

    def _range(self, cells: str) -> str:
        return f"{quote(self._tab, safe='')}!{cells}"

    def _get(self, cells: str) -> list[list[str]]:
        url = f"{API}/{self._id}/values/{self._range(cells)}"
        resp = requests.get(
            url, headers=self._headers(), params={"majorDimension": "ROWS"}, timeout=30
        )
        if resp.status_code == 404:
            raise RuntimeError("таблица или лист не найдены — проверьте GOOGLE_SHEETS_ID")
        if not resp.ok:
            raise RuntimeError(f"Google Sheets {resp.status_code}: {resp.text[:200]}")
        return resp.json().get("values", [])

    def _put(self, cells: str, values: list[list[str]]):
        url = f"{API}/{self._id}/values/{self._range(cells)}"
        resp = requests.put(
            url,
            headers=self._headers(),
            params={"valueInputOption": "RAW"},
            json={"values": values},
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Google Sheets {resp.status_code}: {resp.text[:200]}")

    def _append(self, values: list[str]):
        url = f"{API}/{self._id}/values/{self._range('A1')}:append"
        resp = requests.post(
            url,
            headers=self._headers(),
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            json={"values": [values]},
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Google Sheets {resp.status_code}: {resp.text[:200]}")

    # ---------- таблица ----------

    def _ensure_header(self):
        if self._get("A1:E1"):
            return
        self._put("A1:E1", [HEADER])
        logger.info("Создана шапка листа «%s» в Google Таблице", self._tab)

    def _load(self):
        values = self._get("A2:E")
        rows: dict[int, dict] = {}
        numbers: dict[int, int] = {}
        for index, row in enumerate(values, start=2):
            if not row or not str(row[0]).strip():
                continue
            try:
                user_id = int(float(str(row[0]).strip()))
            except ValueError:
                continue
            cell = lambda i: str(row[i]).strip() if len(row) > i and row[i] is not None else ""
            rows[user_id] = {
                "user_id": user_id,
                "username": cell(1),
                "full_name": cell(2),
                "role": cell(3) or "buyer",
                "opt_requested": 1 if cell(4) in ("1", "true", "True", "TRUE") else 0,
            }
            numbers[user_id] = index
        self._rows = rows
        self._row_numbers = numbers

    @staticmethod
    def _to_values(user: dict) -> list[str]:
        return [
            str(user["user_id"]),
            user.get("username") or "",
            user.get("full_name") or "",
            user.get("role") or "buyer",
            "1" if user.get("opt_requested") else "0",
        ]

    def _write_row(self, user: dict):
        number = self._row_numbers.get(user["user_id"])
        if number is None:
            self._append(self._to_values(user))
            self._load()
        else:
            self._put(f"A{number}:E{number}", [self._to_values(user)])

    # ---------- публичный интерфейс (как у остальных хранилищ) ----------

    def get_user(self, user_id: int) -> dict | None:
        with self._lock:
            self._load()
            user = self._rows.get(user_id)
            return dict(user) if user is not None else None

    def user_ids(self) -> set[int]:
        with self._lock:
            self._load()
            return set(self._rows)

    def all_users(self) -> list[dict]:
        with self._lock:
            self._load()
            return [dict(u) for u in self._rows.values()]

    def upsert_user(self, user_id: int, username: str, full_name: str) -> dict:
        with self._lock:
            self._load()
            user = self._rows.get(user_id)
            if user is None:
                user = {
                    "user_id": user_id,
                    "username": username,
                    "full_name": full_name,
                    "role": "buyer",
                    "opt_requested": 0,
                }
                self._rows[user_id] = user
            else:
                user["username"] = username
                user["full_name"] = full_name
            self._write_row(user)
            return dict(user)

    def set_role(self, user_id: int, role: str):
        with self._lock:
            self._load()
            user = self._rows.get(user_id)
            if user is None:
                user = {
                    "user_id": user_id,
                    "username": "",
                    "full_name": "",
                    "role": role,
                    "opt_requested": 0,
                }
                self._rows[user_id] = user
            user["role"] = role
            user["opt_requested"] = 0
            self._write_row(user)

    def request_opt(self, user_id: int):
        with self._lock:
            self._load()
            user = self._rows.get(user_id)
            if user is None:
                return
            user["opt_requested"] = 1
            self._write_row(user)

    def clear_opt_request(self, user_id: int):
        with self._lock:
            self._load()
            user = self._rows.get(user_id)
            if user is None:
                return
            user["opt_requested"] = 0
            self._write_row(user)

    def pending_requests(self) -> list[dict]:
        with self._lock:
            self._load()
            return [
                dict(u)
                for u in sorted(self._rows.values(), key=lambda u: u["user_id"])
                if u["opt_requested"] and u["role"] != "wholesaler"
            ]

    def wholesalers(self) -> list[dict]:
        with self._lock:
            self._load()
            return [
                dict(u)
                for u in sorted(self._rows.values(), key=lambda u: u["user_id"])
                if u["role"] == "wholesaler"
            ]

    def users_count(self) -> int:
        with self._lock:
            self._load()
            return len(self._rows)
