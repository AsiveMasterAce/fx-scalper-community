"""Self-contained authentication module for FX Scalper Community Edition.

Uses Werkzeug's salted password hashing (scrypt/pbkdf2) and HMAC-SHA256 signed
expiring session tokens. Zero external dependencies beyond Flask/Werkzeug.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

from werkzeug.security import check_password_hash, generate_password_hash

SESSION_COOKIE_NAME = "mg_session"
DEFAULT_SESSION_TTL_HOURS = 168  # 7 days
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 60


class AuthError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


class AuthManager:
    """File-backed user & session manager with env-var bootstrap and login rate limiting."""

    def __init__(self, store_path: Path) -> None:
        self.store_path = Path(store_path)
        self._lock = threading.RLock()
        self._failed_attempts: dict[str, list[float]] = {}

    def _load(self) -> dict:
        if not self.store_path.exists():
            return {"secret": "", "users": {}, "token_version": 1}
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("secret", "")
                data.setdefault("users", {})
                data.setdefault("token_version", 1)
                return data
        except Exception:
            pass
        return {"secret": "", "users": {}, "token_version": 1}

    def _save(self, data: dict) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _signing_secret(self, data: Optional[dict] = None) -> bytes:
        env_secret = os.getenv("COMMUNITY_AUTH_SECRET", "").strip()
        if env_secret:
            return env_secret.encode("utf-8")
        with self._lock:
            store = data if data is not None else self._load()
            secret = str(store.get("secret") or "").strip()
            if not secret:
                secret = secrets.token_hex(32)
                store["secret"] = secret
                self._save(store)
            return secret.encode("utf-8")

    def _env_admin(self) -> tuple[str, str]:
        user = os.getenv("COMMUNITY_ADMIN_USERNAME", "").strip().lower()
        pwd = os.getenv("COMMUNITY_ADMIN_PASSWORD", "")
        return (user, pwd) if (user and pwd) else ("", "")

    def is_enabled(self) -> bool:
        """True when at least one user account exists or env admin / auth-required is set."""
        env_user, env_pwd = self._env_admin()
        if env_user and env_pwd:
            return True
        if os.getenv("COMMUNITY_AUTH_REQUIRED", "").strip().lower() in {"1", "true", "yes"}:
            return True
        with self._lock:
            return bool(self._load().get("users"))

    def has_users(self) -> bool:
        env_user, env_pwd = self._env_admin()
        if env_user and env_pwd:
            return True
        with self._lock:
            return bool(self._load().get("users"))

    @staticmethod
    def _validate_credentials(username: str, password: str) -> tuple[str, str]:
        clean_user = str(username or "").strip().lower()
        if len(clean_user) < 3 or len(clean_user) > 64 or not all(
            ch.isalnum() or ch in "._-@" for ch in clean_user
        ):
            raise AuthError("Username must be 3–64 characters (letters, numbers, ., _, -, @).")
        pwd = str(password or "")
        if len(pwd) < 8:
            raise AuthError("Password must be at least 8 characters long.")
        return clean_user, pwd

    def create_initial_user(self, username: str, password: str) -> dict:
        clean_user, pwd = self._validate_credentials(username, password)
        with self._lock:
            if self.has_users():
                raise AuthError("An account already exists. Please sign in instead.", status_code=409)
            store = self._load()
            store["users"][clean_user] = {
                "username": clean_user,
                "role": "admin",
                "password_hash": generate_password_hash(pwd),
                "created_at": int(time.time()),
            }
            if not store.get("secret"):
                store["secret"] = secrets.token_hex(32)
            self._save(store)
            token = self._issue_token(clean_user, "admin", store)
            return {"username": clean_user, "role": "admin", "token": token}

    def _check_rate_limit(self, key: str) -> None:
        now = time.time()
        with self._lock:
            attempts = [ts for ts in self._failed_attempts.get(key, []) if now - ts < LOCKOUT_SECONDS]
            self._failed_attempts[key] = attempts
            if len(attempts) >= MAX_LOGIN_ATTEMPTS:
                wait = max(1, int(LOCKOUT_SECONDS - (now - attempts[0])))
                raise AuthError(f"Too many failed login attempts. Try again in {wait}s.", status_code=429)

    def _record_failure(self, key: str) -> None:
        with self._lock:
            self._failed_attempts.setdefault(key, []).append(time.time())

    def _clear_failures(self, key: str) -> None:
        with self._lock:
            self._failed_attempts.pop(key, None)

    def authenticate(self, username: str, password: str, *, client_key: str = "default") -> dict:
        clean_user = str(username or "").strip().lower()
        pwd = str(password or "")
        rate_key = f"{client_key}:{clean_user}"
        self._check_rate_limit(rate_key)

        env_user, env_pwd = self._env_admin()
        with self._lock:
            store = self._load()
            user_rec = (store.get("users") or {}).get(clean_user)
            valid = False
            role = "admin"
            if user_rec and check_password_hash(str(user_rec.get("password_hash") or ""), pwd):
                valid = True
                role = str(user_rec.get("role") or "admin")
            elif env_user and clean_user == env_user and hmac.compare_digest(pwd.encode("utf-8"), env_pwd.encode("utf-8")):
                valid = True
                role = "admin"

        if not valid:
            self._record_failure(rate_key)
            raise AuthError("Invalid username or password.", status_code=401)

        self._clear_failures(rate_key)
        token = self._issue_token(clean_user, role, store)
        return {"username": clean_user, "role": role, "token": token}

    def change_password(self, username: str, current_password: str, new_password: str) -> dict:
        clean_user = str(username or "").strip().lower()
        _, valid_new = self._validate_credentials(clean_user, new_password)
        with self._lock:
            store = self._load()
            user_rec = (store.get("users") or {}).get(clean_user)
            env_user, env_pwd = self._env_admin()
            if user_rec:
                if not check_password_hash(str(user_rec.get("password_hash") or ""), str(current_password or "")):
                    raise AuthError("Current password is incorrect.", status_code=401)
            elif env_user and clean_user == env_user:
                if not hmac.compare_digest(str(current_password or "").encode("utf-8"), env_pwd.encode("utf-8")):
                    raise AuthError("Current password is incorrect.", status_code=401)
                user_rec = {"username": clean_user, "role": "admin", "created_at": int(time.time())}
                store["users"][clean_user] = user_rec
            else:
                raise AuthError("User account not found.", status_code=404)

            user_rec["password_hash"] = generate_password_hash(valid_new)
            store["token_version"] = int(store.get("token_version") or 1) + 1
            self._save(store)
            token = self._issue_token(clean_user, str(user_rec.get("role") or "admin"), store)
            return {"username": clean_user, "role": str(user_rec.get("role") or "admin"), "token": token}

    def _issue_token(self, username: str, role: str, store: dict) -> str:
        ttl_hours = float(os.getenv("COMMUNITY_SESSION_TTL_HOURS", str(DEFAULT_SESSION_TTL_HOURS)) or DEFAULT_SESSION_TTL_HOURS)
        payload = {
            "u": username,
            "r": role,
            "v": int(store.get("token_version") or 1),
            "exp": int(time.time() + max(1.0, ttl_hours) * 3600.0),
        }
        body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(self._signing_secret(store), body.encode("ascii"), hashlib.sha256).digest()
        return f"{body}.{_b64url_encode(sig)}"

    def verify_token(self, token: Optional[str]) -> Optional[dict]:
        raw = str(token or "").strip()
        if not raw or "." not in raw:
            return None
        try:
            body, sig_b64 = raw.split(".", 1)
            with self._lock:
                store = self._load()
                expected_sig = hmac.new(self._signing_secret(store), body.encode("ascii"), hashlib.sha256).digest()
                current_version = int(store.get("token_version") or 1)
            if not hmac.compare_digest(_b64url_decode(sig_b64), expected_sig):
                return None
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
            if int(payload.get("exp") or 0) < int(time.time()):
                return None
            if int(payload.get("v") or 0) != current_version:
                return None
            username = str(payload.get("u") or "").strip().lower()
            if not username:
                return None
            return {"username": username, "role": str(payload.get("r") or "admin")}
        except Exception:
            return None

    def clear_for_tests(self) -> None:
        with self._lock:
            self._failed_attempts.clear()
            if self.store_path.exists():
                try:
                    self.store_path.unlink()
                except OSError:
                    pass
