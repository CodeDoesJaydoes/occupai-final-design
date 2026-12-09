"""Single-operator, offline workspace access. No camera or hardware ownership."""
from __future__ import annotations

from collections import deque
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time

COOKIE_NAME = "tablepulse_session"
SESSION_SECONDS = 8 * 60 * 60
IDLE_SECONDS = 60 * 60


class AccessError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class WorkspaceAccess:
    def __init__(self, project_root: Path):
        self.path = project_root / "data/auth/operator.json"
        self.lock = threading.RLock()
        self.sessions: dict[str, dict] = {}
        self.attempts: deque[float] = deque()

    def _account(self):
        try:
            data = json.loads(self.path.read_text())
            if (data.get("scheme") != "scrypt-131072-8-1"
                    or not isinstance(data.get("username"), str)
                    or len(bytes.fromhex(data["salt"])) != 32
                    or len(bytes.fromhex(data["password_hash"])) != 32):
                raise ValueError("Invalid account record")
            return data
        except FileNotFoundError:
            return None
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise OSError("Workspace account needs local recovery.") from exc

    @staticmethod
    def _derive(password: str, salt: bytes) -> bytes:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=131072,
                              r=8, p=1, dklen=32, maxmem=256 * 1024 * 1024)

    def _throttle(self):
        now = time.monotonic()
        while self.attempts and self.attempts[0] <= now - 15 * 60:
            self.attempts.popleft()
        if len(self.attempts) >= 10:
            raise AccessError("Too many attempts. Try again in 15 minutes.", 429)
        self.attempts.append(now)

    def create_account(self, username, password):
        return self._create_account(username, password, minimum_length=12)

    def create_default_manager_account(self):
        """Provision the owner's explicitly requested local defaults, once only."""
        return self._create_account("manager", "manager", minimum_length=7)

    def _create_account(self, username, password, *, minimum_length):
        with self.lock:
            self._throttle()
            if self._account() is not None:
                raise AccessError("This workspace already has an account. Sign in instead.", 409)
            if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9._-]{3,40}", username.strip()):
                raise AccessError("Use 3–40 letters, numbers, dots, underscores or dashes for your username.")
            if not isinstance(password, str) or not minimum_length <= len(password) <= 128:
                raise AccessError(f"Choose a password between {minimum_length} and 128 characters.")
            salt = secrets.token_bytes(32)
            account = {"username": username.strip(), "scheme": "scrypt-131072-8-1",
                       "salt": salt.hex(), "password_hash": self._derive(password, salt).hex()}
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError as exc:
                raise AccessError("This workspace already has an account. Sign in instead.", 409) from exc
            with os.fdopen(fd, "w") as stream:
                json.dump(account, stream)
                stream.flush()
                os.fsync(stream.fileno())
            self.attempts.clear()
            return self._issue(account["username"])

    def login(self, username, password):
        with self.lock:
            self._throttle()
            account = self._account()
            if account is None:
                raise AccessError("Create the local workspace account first.", 409)
            if not isinstance(username, str) or not isinstance(password, str) or len(password) > 128:
                raise AccessError("Username or password is incorrect.", 401)
            candidate = self._derive(password, bytes.fromhex(account["salt"]))
            correct = hmac.compare_digest(candidate, bytes.fromhex(account["password_hash"]))
            if not correct or username.strip().casefold() != account["username"].casefold():
                raise AccessError("Username or password is incorrect.", 401)
            self.attempts.clear()
            return self._issue(account["username"])

    def _issue(self, username):
        now = time.monotonic()
        self._prune(now)
        # A small local operator workspace needs only a bounded number of sessions.
        if len(self.sessions) >= 32:
            del self.sessions[min(self.sessions, key=lambda key: self.sessions[key]["last_seen"])]
        token = secrets.token_urlsafe(32)
        self.sessions[hashlib.sha256(token.encode()).hexdigest()] = {
            "username": username, "created": now, "last_seen": now}
        return token

    def _prune(self, now):
        for key, value in list(self.sessions.items()):
            if now - value["created"] >= SESSION_SECONDS or now - value["last_seen"] >= IDLE_SECONDS:
                del self.sessions[key]

    def session(self, token):
        with self.lock:
            self._prune(time.monotonic())
            key = hashlib.sha256(token.encode()).hexdigest() if token else ""
            session = self.sessions.get(key)
            if session:
                session["last_seen"] = time.monotonic()
                return {"username": session["username"]}
            return None

    def logout(self, token):
        with self.lock:
            self.sessions.pop(hashlib.sha256(token.encode()).hexdigest(), None)

    def status(self, token):
        with self.lock:
            session = self.session(token)
            return {"configured": self._account() is not None,
                    "authenticated": session is not None, **(session or {})}
