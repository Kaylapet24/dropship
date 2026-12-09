"""Logins: the built-in admin from .env plus user accounts (agents) stored in the database.

* Browser users log in at /login and get a signed, HttpOnly session cookie.
* The .env admin can also use HTTP Basic auth (handy for curl and tests).
* Route dependencies: require_admin (admin pages), require_user (any logged-in user).
"""
import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status
from fastapi.responses import Response

from app.config import settings
from app.core.models import User
from app.db import SessionLocal

COOKIE = "ds_session"
SESSION_DAYS = 14
ENV_ADMIN = "__env_admin__"


class LoginRequired(Exception):
    pass


class NotAllowed(Exception):
    """Logged in, but this page is for admins."""


@dataclass
class CurrentUser:
    id: int | None          # None = the built-in .env admin
    username: str
    role: str
    auto_approve: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    h = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, h = stored.split("$")
        calc = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                              dklen=32)
        return algo == "scrypt" and hmac.compare_digest(calc, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


def check_password_rules(password: str) -> None:
    if len(password) < 10:
        raise ValueError("Password must be at least 10 characters")


# ---------------------------------------------------------------- session cookie
def _secret() -> bytes:
    base = settings.secret_key or f"dropship|{settings.admin_username}|{settings.admin_password}"
    return hashlib.sha256(base.encode()).digest()


def _env_admin_version() -> str:
    # changes when ADMIN_PASSWORD changes -> old admin sessions stop working
    return hashlib.sha256(f"v|{settings.admin_password}".encode()).hexdigest()[:16]


def make_session(username: str, version) -> str:
    payload = json.dumps({"u": username, "v": version, "exp": int(time.time()) + SESSION_DAYS * 86400},
                         separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    sig = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def read_session(token: str | None) -> dict | None:
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    if not hmac.compare_digest(sig, hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except ValueError:
        return None
    return data if data.get("exp", 0) > time.time() else None


def is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")


def set_session_cookie(response: Response, request: Request, username: str, version) -> None:
    response.set_cookie(COOKIE, make_session(username, version), max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=is_https(request), path="/")


# ---------------------------------------------------------------- who is this?
def env_admin() -> CurrentUser:
    return CurrentUser(None, settings.admin_username, "admin")


def authenticate(username: str, password: str) -> tuple[CurrentUser, object] | None:
    """Returns (user, session_version) or None."""
    username = username.strip()
    if hmac.compare_digest(username.encode(), settings.admin_username.encode()) and \
            hmac.compare_digest(password.encode(), settings.admin_password.encode()):
        return env_admin(), _env_admin_version()
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.username == username).first()
        if u and u.active and verify_password(password, u.password_hash):
            from app.core.timeutil import utcnow
            u.last_login_at = utcnow()
            db.commit()
            return CurrentUser(u.id, u.username, u.role, u.auto_approve), u.token_version
    finally:
        db.close()
    return None


def _from_basic(request: Request) -> CurrentUser | None:
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("basic "):
        return None
    try:
        user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
    except ValueError:
        return None
    if hmac.compare_digest(user.encode(), settings.admin_username.encode()) and \
            hmac.compare_digest(pw.encode(), settings.admin_password.encode()):
        return env_admin()
    return None


def current_user(request: Request) -> CurrentUser | None:
    if hasattr(request.state, "user"):
        return request.state.user
    user = _from_basic(request)
    if user is None and (data := read_session(request.cookies.get(COOKIE))):
        if data["u"] == ENV_ADMIN:
            if data.get("v") == _env_admin_version():
                user = env_admin()
        else:
            db = SessionLocal()
            try:
                u = db.query(User).filter(User.username == data["u"]).first()
                if u and u.active and u.token_version == data.get("v"):
                    user = CurrentUser(u.id, u.username, u.role, u.auto_approve)
            finally:
                db.close()
    request.state.user = user
    return user


def _csrf_check(request: Request) -> None:
    # Session cookies are SameSite=Lax, and POSTs must also come from this site.
    if request.method == "POST":
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.url.netloc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-site request blocked")


def require_user(request: Request) -> CurrentUser:
    user = current_user(request)
    if user is None:
        raise LoginRequired()
    _csrf_check(request)
    return user


def require_admin(request: Request) -> CurrentUser:
    user = require_user(request)
    if not user.is_admin:
        raise NotAllowed()
    return user


# ---------------------------------------------------------------- brute-force brake
_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()
MAX_FAILS, WINDOW_S = 8, 900


def too_many_attempts(key: str) -> bool:
    with _fails_lock:
        now = time.time()
        _fails[key] = [t for t in _fails.get(key, []) if now - t < WINDOW_S]
        return len(_fails[key]) >= MAX_FAILS


def record_failure(key: str) -> None:
    with _fails_lock:
        _fails.setdefault(key, []).append(time.time())


def clear_failures(key: str) -> None:
    with _fails_lock:
        _fails.pop(key, None)
