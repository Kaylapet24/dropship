"""Core pages: dashboard, settings, connections, activity, job controls."""
import secrets
import time
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.activity import log_activity
from app.core.models import ActivityLog, OAuthToken
from app.core.settings_store import CORE_SETTINGS, get_setting, set_setting
from app.core.web import redirect, render
from app.db import get_db
from app.integrations.aliexpress import AliExpressClient
from app.core.timeutil import utcnow
from app.integrations.clients import get_ali, get_ebay, save_ali_token
from app.integrations.ebay import user_scopes
from app.integrations.ebay_keys import check_keys, format_problems

router = APIRouter()


@router.get("/")
def dashboard(request: Request, db: Session = Depends(get_db)):
    cards = [m.dashboard(db) for m in request.app.state.modules if m.dashboard]
    recent = db.scalars(select(ActivityLog).order_by(ActivityLog.ts.desc()).limit(15)).all()
    return render(request, "dashboard.html", cards=cards, recent=recent, jobs=request.app.state.jobs.status(),
                  automation=get_setting(db, "core.automation_enabled"))


@router.post("/jobs/{job_id}/run")
def run_job(request: Request, job_id: str):
    jobs = request.app.state.jobs
    if job_id not in jobs.jobs:
        return redirect("/", "Unknown job", error=True)
    jobs.run_in_background(job_id)
    return redirect(request.headers.get("referer") or "/", f"Started: {jobs.jobs[job_id].name}")


@router.post("/automation/toggle")
def toggle_automation(db: Session = Depends(get_db)):
    new = not get_setting(db, "core.automation_enabled")
    set_setting(db, "core.automation_enabled", new)
    log_activity(db, "core", f"Automation {'RESUMED' if new else 'PAUSED'}", level="info" if new else "warn")
    return redirect("/", f"Automation {'resumed' if new else 'paused'}")


# ---------------- settings ----------------
def _sections(request):
    sections = [("General", CORE_SETTINGS)]
    sections += [(m.name, m.settings) for m in request.app.state.modules if m.settings]
    return sections


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db)):
    sections = [(name, [(d, get_setting(db, d.key)) for d in defs]) for name, defs in _sections(request)]
    return render(request, "settings.html", sections=sections)


@router.post("/settings")
async def save_settings(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        for _, defs in _sections(request):
            for d in defs:
                set_setting(db, d.key, d.parse(form.get(d.key)))
    except ValueError as e:
        db.rollback()
        return redirect("/settings", str(e), error=True)
    db.commit()
    request.app.state.jobs.reschedule_all()
    log_activity(db, "core", "Settings updated")
    return redirect("/settings", "Settings saved")


# ---------------- connections ----------------
@router.get("/connections")
def connections(request: Request, db: Session = Depends(get_db)):
    from app.core.ebay_compliance import EbayDeletionNotice
    from sqlalchemy import func
    tok = db.get(OAuthToken, "aliexpress")
    t = settings.ebay_deletion_verification_token
    token_ok = 32 <= len(t) <= 80 and all(c.isalnum() or c in "_-" for c in t)
    return render(request, "connections.html", tok=tok, token_ok=token_ok,
                  deletion_count=db.scalar(select(func.count()).select_from(EbayDeletionNotice)),
                  last_deletion=db.scalar(select(func.max(EbayDeletionNotice.received_at))),
                  ebay_tok=db.get(OAuthToken, "ebay"),
                  key_problems=None if settings.mock_apis else format_problems(
                      settings.ebay_client_id, settings.ebay_client_secret, settings.ebay_env),
                  callback=f"{settings.public_base_url.rstrip('/')}/connections/aliexpress/callback")


# ---- eBay: "Connect eBay" catches the refresh token automatically ----
_ebay_states: dict[str, float] = {}


@router.post("/connections/ebay/check-keys")
def ebay_check_keys():
    problems = check_keys(settings.ebay_client_id, settings.ebay_client_secret, settings.ebay_env)
    if problems:
        return redirect("/connections", " | ".join(problems), error=True)
    return redirect("/connections", "eBay accepted your App ID and Cert ID")


@router.get("/connections/ebay/authorize")
def ebay_authorize():
    if settings.mock_apis:
        return redirect("/connections", "Mock mode: nothing to connect")
    problems = check_keys(settings.ebay_client_id, settings.ebay_client_secret, settings.ebay_env)
    if problems:
        return redirect("/connections", "Fix your eBay keys first: " + " | ".join(problems), error=True)
    if not settings.ebay_runame:
        return redirect("/connections", "Set EBAY_RUNAME in .env first (see the eBay card below)", error=True)
    state = secrets.token_urlsafe(24)
    now = time.time()
    for k in [k for k, t in _ebay_states.items() if now - t > 900]:
        _ebay_states.pop(k)
    _ebay_states[state] = now
    return redirect(f"{settings.ebay_auth_host}/oauth2/authorize?" + urlencode({
        "client_id": settings.ebay_client_id.strip(), "redirect_uri": settings.ebay_runame.strip(),
        "response_type": "code", "scope": user_scopes(),
        "state": state, "prompt": "login"}))


@router.get("/connections/ebay/callback")
def ebay_callback(code: str = "", state: str = "", isAuthSuccessful: str = "", error: str = "",
                  db: Session = Depends(get_db)):
    if error or isAuthSuccessful.lower() == "false" or not code:
        return redirect("/connections", f"eBay sign-in was cancelled or failed ({error or 'no code returned'}). "
                                        "Click Connect eBay to try again.", error=True)
    if state not in _ebay_states:
        return redirect("/connections", "This sign-in link expired or was already used. "
                                        "Click Connect eBay again.", error=True)
    _ebay_states.pop(state)
    r = httpx.post(f"{settings.ebay_api_host}/identity/v1/oauth2/token",
                   auth=(settings.ebay_client_id.strip(), settings.ebay_client_secret.strip()),
                   data={"grant_type": "authorization_code", "code": code,
                         "redirect_uri": settings.ebay_runame.strip()}, timeout=30)
    if r.status_code != 200:
        return redirect("/connections", f"eBay refused the code ({r.status_code}): {r.text[:300]}", error=True)
    d = r.json()
    now = utcnow()
    data = {"access_token": d["access_token"], "refresh_token": d["refresh_token"],
            "access_expires_at": now + timedelta(seconds=int(d.get("expires_in", 7200))),
            "refresh_expires_at": now + timedelta(seconds=int(d.get("refresh_token_expires_in", 0)))}
    tok = db.get(OAuthToken, "ebay")
    if tok is None:
        db.add(OAuthToken(provider="ebay", **data))
    else:
        for k, v in data.items():
            setattr(tok, k, v)
    db.commit()
    ebay = get_ebay()
    if hasattr(ebay, "forget_token"):
        ebay.forget_token()
    log_activity(db, "core", "eBay connected: refresh token saved")
    return redirect("/connections", "eBay connected. The refresh token is saved; you don't need to put it in .env.")


@router.get("/connections/aliexpress/authorize")
def ali_authorize():
    cb = f"{settings.public_base_url.rstrip('/')}/connections/aliexpress/callback"
    if not settings.ali_configured and not settings.mock_apis:
        return redirect("/connections", "Set ALI_APP_KEY and ALI_APP_SECRET in .env first", error=True)
    return redirect(AliExpressClient.authorize_url(cb))


@router.get("/connections/aliexpress/callback")
def ali_callback(code: str = "", db: Session = Depends(get_db)):
    if not code:
        return redirect("/connections", "AliExpress did not return an authorization code", error=True)
    if settings.mock_apis:
        return redirect("/connections", "Mock mode: AliExpress authorization simulated")
    try:
        data = AliExpressClient(lambda: None).create_token(code)
    except Exception as e:  # noqa: BLE001
        return redirect("/connections", f"Token exchange failed: {e}", error=True)
    save_ali_token(db, data)
    log_activity(db, "core", f"AliExpress authorized ({data.get('account') or 'account'})")
    return redirect("/connections", "AliExpress connected")


@router.post("/connections/test")
def test_connections(db: Session = Depends(get_db)):
    from datetime import timedelta
    from app.core.timeutil import utcnow
    out = []
    try:
        n = sum(1 for _ in get_ebay().iter_orders(utcnow() - timedelta(days=1)))
        out.append(f"eBay OK ({n} orders in last 24h)")
    except Exception as e:  # noqa: BLE001
        out.append(f"eBay FAILED: {e}")
    # Any product id works: we only need to prove signing + token are accepted.
    res = get_ali(db).check_product("1005006034329185", None)
    out.append(f"AliExpress FAILED: {res.reason}" if res.state == "error" else "AliExpress OK")
    failed = any("FAILED" in o for o in out)
    return redirect("/connections", " · ".join(out), error=failed)


# ---------------- activity ----------------
@router.get("/activity")
def activity(request: Request, module: str = "", level: str = "", db: Session = Depends(get_db)):
    stmt = select(ActivityLog).order_by(ActivityLog.ts.desc()).limit(500)
    if module:
        stmt = stmt.where(ActivityLog.module == module)
    if level:
        stmt = stmt.where(ActivityLog.level == level)
    return render(request, "activity.html", rows=db.scalars(stmt).all(), module=module, level=level)
