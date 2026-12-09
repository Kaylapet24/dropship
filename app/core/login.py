"""Login, logout and password change pages."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.core import security as sec
from app.core.models import User
from app.core.web import redirect, render
from app.db import get_db

public_router = APIRouter()     # /login (no login needed)
account_router = APIRouter()    # /account/* (any logged-in user)


def home_for(user: sec.CurrentUser, request: Request) -> str:
    if user.is_admin:
        return "/"
    return getattr(request.app.state, "agent_home", "/account/password")


def _safe_next(nxt: str) -> str | None:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and not nxt.startswith("/login") else None


@public_router.get("/login")
def login_form(request: Request, next: str = ""):
    user = sec.current_user(request)
    if user:
        return RedirectResponse(_safe_next(next) or home_for(user, request), status_code=303)
    return render(request, "login.html", next=next)


@public_router.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("")):
    sec._csrf_check(request)
    key = f"{request.client.host if request.client else '?'}|{username.strip().lower()}"
    if sec.too_many_attempts(key):
        return render(request, "login.html", next=next, error="Too many attempts. Wait 15 minutes and try again.")
    result = sec.authenticate(username, password)
    if result is None:
        sec.record_failure(key)
        return render(request, "login.html", next=next, error="Wrong username or password.")
    sec.clear_failures(key)
    user, version = result
    resp = RedirectResponse(_safe_next(next) or home_for(user, request), status_code=303)
    sec.set_session_cookie(resp, request, sec.ENV_ADMIN if user.id is None else user.username, version)
    return resp


@public_router.post("/logout")
def logout(request: Request):
    sec._csrf_check(request)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(sec.COOKIE, path="/")
    return resp


@account_router.get("/account/password")
def password_form(request: Request, user: sec.CurrentUser = Depends(sec.require_user)):
    return render(request, "password.html")


@account_router.post("/account/password")
def change_password(request: Request, current: str = Form(...), new: str = Form(...), again: str = Form(...),
                    user: sec.CurrentUser = Depends(sec.require_user), db: Session = Depends(get_db)):
    if user.id is None:
        return redirect("/account/password", "The main admin password is set in .env (ADMIN_PASSWORD).", error=True)
    u = db.get(User, user.id)
    if not sec.verify_password(current, u.password_hash):
        return redirect("/account/password", "Current password is wrong", error=True)
    if new != again:
        return redirect("/account/password", "The new passwords don't match", error=True)
    try:
        sec.check_password_rules(new)
    except ValueError as e:
        return redirect("/account/password", str(e), error=True)
    u.password_hash = sec.hash_password(new)
    u.token_version += 1   # log out other devices
    db.commit()
    resp = redirect(home_for(user, request), "Password changed")
    sec.set_session_cookie(resp, request, u.username, u.token_version)
    return resp
