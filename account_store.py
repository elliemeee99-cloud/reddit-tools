"""Thread-safe JSON account storage for the local console."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


CONFIG_DIR = Path(os.path.expanduser("~/.config/reddit_auto"))
ACCOUNTS_FILE = CONFIG_DIR / "accounts.json"


class TokenInvalidError(ValueError):
    """Raised when Reddit rejects an OAuth token with HTTP 401."""


class AccountStore:
    def __init__(self, path: Path = ACCOUNTS_FILE) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            self._write({"accounts": []})

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {"accounts": []}
        if isinstance(data, list):
            data = {"accounts": data}
        if not isinstance(data.get("accounts"), list):
            data["accounts"] = []
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(prefix="accounts-", suffix=".json", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    @staticmethod
    def public(account: dict[str, Any]) -> dict[str, Any]:
        result = dict(account)
        result.pop("token", None)
        result["has_token"] = bool(account.get("token"))
        return result

    def list(self, public: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            accounts = self._read()["accounts"]
            return [self.public(a) if public else dict(a) for a in accounts]

    def get(self, username: str, public: bool = True) -> dict[str, Any] | None:
        with self._lock:
            account = next((a for a in self._read()["accounts"] if a.get("username", "").lower() == username.lower()), None)
            if account is None:
                return None
            return self.public(account) if public else dict(account)

    def add(self, username: str, token: str) -> dict[str, Any]:
        username, token = username.strip(), token.strip()
        if not username or not token:
            raise ValueError("用户名和 token 不能为空")
        with self._lock:
            data = self._read()
            if any(a.get("username", "").lower() == username.lower() for a in data["accounts"]):
                raise ValueError("账号已存在")
            # 尝试通过 API 获取实时数据。SafeRedditAPI 的 401 分支不会尝试浏览器刷新。
            try:
                from farm_worker import SafeRedditAPI

                api = SafeRedditAPI(token, username)
                me = api.me()
                name = me.get("name", username)
                link_karma = me.get("link_karma", 0)
                comment_karma = me.get("comment_karma", 0)
            except TokenInvalidError:
                raise ValueError("Token 无效")
            account = {
                "username": name,
                "token": token,
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "link_karma": link_karma,
                "comment_karma": comment_karma,
                "joined_subs": [],
                "last_operation": None,
                "status": "未校验",
            }
            data["accounts"].append(account)
            self._write(data)
            return self.public(account)

    def update_token(self, username: str, token: str) -> dict[str, Any] | None:
        """Validate and atomically persist a replacement token.

        The account lookup happens before the network request so callers can
        reliably distinguish a missing account from an invalid token.
        """
        token = token.strip()
        if not token:
            raise ValueError("Token 不能为空")

        with self._lock:
            data = self._read()
            account = next(
                (a for a in data["accounts"] if a.get("username", "").lower() == username.lower()),
                None,
            )
            if account is None:
                return None

            from farm_worker import SafeRedditAPI

            api = SafeRedditAPI(token, account.get("username", username))
            me = api.me()
            actual_username = me.get("name")
            if not actual_username or actual_username.lower() != account.get("username", "").lower():
                raise TokenInvalidError("Token 无效")

            account["token"] = token
            account["token_updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            self._write(data)
            return self.public(account)

    def update(self, username: str, values: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            data = self._read()
            for account in data["accounts"]:
                if account.get("username", "").lower() == username.lower():
                    account.update(values)
                    self._write(data)
                    return self.public(account)
            return None

    def delete(self, username: str) -> bool:
        with self._lock:
            data = self._read()
            before = len(data["accounts"])
            data["accounts"] = [a for a in data["accounts"] if a.get("username", "").lower() != username.lower()]
            if len(data["accounts"]) == before:
                return False
            self._write(data)
            return True
