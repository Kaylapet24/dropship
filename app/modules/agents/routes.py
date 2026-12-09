from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.activity import log_activity
from app.core.models import User
from app.core.security import CurrentUser, check_password_rules, hash_password, require_admin, require_user
from app.core.settings_store import get_setting
from app.core.timeutil import utcnow
from app.core.web import redirect, render
from app.db import get_db
from app.integrations.clients import get_ebay
from app.modules.agents import service
from app.modules.agents.models import A, AgentAssignment
from app.modules.agents.service import AgentError

agent_router = APIRouter()   # agents (and admin) — /agents/pool, /agents/mine
router = APIRouter()         # admin only — /agents, /agents/people, /agents/ledger
BASE = "/agents"
CARRIERS = ["USPS", "UPS", "FedEx", "DHL", "Cainiao", "YunExpress", "4PX", "YANWEN", "China Post", "Other"]


# ================================================================ agent pages
@agent_router.get("/pool")
def pool_page(request: Request, user: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    service.expire_due(db, get_ebay())
    held = service.holds(db, user.id) if user.id else 0
    return render(request, "agents/pool.html", items=service.pool(db), held=held,
                  limit=int(get_setting(db, "agents.max_holds")),
                  hours=get_setting(db, "agents.reservation_hours"),
                  price_for=lambda m: service.price_for(db, m))


@agent_router.post("/pool/{line_id}/reserve")
def reserve(line_id: int, user: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    try:
        service.reserve(db, user, line_id, get_ebay())
    except AgentError as e:
        return redirect(f"{BASE}/pool", str(e), error=True)
    return redirect(f"{BASE}/mine", "Reserved. Order it on AliExpress, then enter the order number here.")


@agent_router.get("/mine")
def mine(request: Request, user: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    if user.id is None:
        return redirect(BASE, "This page is for agent accounts")
    service.expire_due(db, get_ebay())
    rows = db.scalars(select(AgentAssignment).where(AgentAssignment.agent_id == user.id)
                      .order_by(AgentAssignment.reserved_at.desc()).limit(200)).all()
    active = [a for a in rows if a.status in A.OPEN]
    done = [a for a in rows if a.status not in A.OPEN][:50]
    s = service.stats(db).get(user.id, {})
    return render(request, "agents/mine.html", active=active, done=done, A=A, s=s, carriers=CARRIERS,
                  now=utcnow())


@agent_router.post("/mine/{aid}/release")
def release(aid: int, user: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    try:
        service.release(db, user, aid, get_ebay())
    except AgentError as e:
        return redirect(f"{BASE}/mine", str(e), error=True)
    return redirect(f"{BASE}/mine", "Released back to the pool")


@agent_router.post("/mine/{aid}/order")
def submit_order(aid: int, ali_order_id: str = Form(...), user: CurrentUser = Depends(require_user),
                 db: Session = Depends(get_db)):
    try:
        service.submit_order(db, user, aid, ali_order_id, get_ebay())
    except AgentError as e:
        return redirect(f"{BASE}/mine", str(e), error=True)
    return redirect(f"{BASE}/mine", "Order number saved. Add the tracking number when AliExpress shows it.")


@agent_router.post("/mine/{aid}/tracking")
def submit_tracking(aid: int, tracking_number: str = Form(...), carrier: str = Form(...),
                    user: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    try:
        auto = service.submit_tracking(db, user, aid, tracking_number, carrier, get_ebay())
    except AgentError as e:
        return redirect(f"{BASE}/mine", str(e), error=True)
    return redirect(f"{BASE}/mine", "Tracking accepted and approved." if auto
                    else "Tracking submitted. It will be reviewed by the admin.")


# ================================================================ admin pages
def _admin_name(user: CurrentUser) -> str:
    return user.username


@router.get("")
def overview(request: Request, db: Session = Depends(get_db)):
    service.expire_due(db, get_ebay())
    open_rows = db.scalars(select(AgentAssignment).where(AgentAssignment.status.in_(A.OPEN))
                           .order_by(AgentAssignment.submitted_at.is_(None), AgentAssignment.submitted_at,
                                     AgentAssignment.reserved_at)).all()
    review = [a for a in open_rows if a.status == A.SUBMITTED]
    others = [a for a in open_rows if a.status != A.SUBMITTED]
    return render(request, "agents/admin.html", review=review, others=others, A=A,
                  pool_count=len(service.pool(db)), now=utcnow())


def _get(db, aid) -> AgentAssignment:
    a = db.get(AgentAssignment, aid)
    if a is None:
        raise AgentError("Not found")
    return a


@router.post("/a/{aid}/approve")
def approve(aid: int, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    try:
        ok = service.approve(db, _get(db, aid), _admin_name(user), get_ebay())
    except AgentError as e:
        return redirect(BASE, str(e), error=True)
    return redirect(BASE, "Approved and tracking sent to eBay" if ok else
                    "Not approved: eBay refused the tracking (see the alert on the order)", error=not ok)


@router.post("/a/{aid}/fix")
def fix(aid: int, note: str = Form(""), user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    try:
        service.request_fix(db, _get(db, aid), _admin_name(user), note)
    except AgentError as e:
        return redirect(BASE, str(e), error=True)
    return redirect(BASE, "Sent back to the agent")


@router.post("/a/{aid}/return")
def return_to_pool(aid: int, note: str = Form(""), user: CurrentUser = Depends(require_admin),
                   db: Session = Depends(get_db)):
    try:
        service.return_to_pool(db, _get(db, aid), _admin_name(user), note, get_ebay())
    except AgentError as e:
        return redirect(BASE, str(e), error=True)
    return redirect(BASE, "Returned to the pool")


@router.get("/people")
def people(request: Request, db: Session = Depends(get_db)):
    agents = db.scalars(select(User).where(User.role == "agent").order_by(User.username)).all()
    return render(request, "agents/people.html", agents=agents, stats=service.stats(db))


@router.post("/people")
def create_person(username: str = Form(...), password: str = Form(...), auto_approve: str = Form(""),
                  db: Session = Depends(get_db)):
    try:
        u = service.create_agent(db, username, password, auto_approve == "on")
    except ValueError as e:
        return redirect(f"{BASE}/people", str(e), error=True)
    return redirect(f"{BASE}/people", f"Agent {u.username} created. Send them the login page and password.")


@router.post("/people/{uid}/toggle")
def toggle(uid: int, field: str = Form(...), db: Session = Depends(get_db)):
    u = db.get(User, uid)
    if not u or u.role != "agent" or field not in ("auto_approve", "active"):
        return redirect(f"{BASE}/people", "Not found", error=True)
    setattr(u, field, not getattr(u, field))
    if field == "active" and not u.active:
        u.token_version += 1  # logs them out
    label = {"auto_approve": "Auto-approve", "active": "Account"}[field]
    state = ("on" if u.auto_approve else "off") if field == "auto_approve" else ("enabled" if u.active else "disabled")
    log_activity(db, service.MOD, f"{u.username}: {label} {state}")
    db.commit()
    return redirect(f"{BASE}/people", f"{u.username}: {label} {state}")


@router.post("/people/{uid}/password")
def reset_password(uid: int, password: str = Form(...), db: Session = Depends(get_db)):
    u = db.get(User, uid)
    try:
        check_password_rules(password)
    except ValueError as e:
        return redirect(f"{BASE}/people", str(e), error=True)
    u.password_hash = hash_password(password)
    u.token_version += 1
    log_activity(db, service.MOD, f"{u.username}: password reset by admin")
    db.commit()
    return redirect(f"{BASE}/people", f"New password set for {u.username}; they were logged out")


@router.get("/ledger")
def ledger(request: Request, agent: int | None = None, db: Session = Depends(get_db)):
    agents = db.scalars(select(User).where(User.role == "agent").order_by(User.username)).all()
    q = select(AgentAssignment).where(AgentAssignment.status == A.APPROVED)
    if agent:
        q = q.where(AgentAssignment.agent_id == agent)
    rows = db.scalars(q.order_by(AgentAssignment.paid_at.is_not(None), AgentAssignment.reviewed_at.desc())
                      .limit(500)).all()
    return render(request, "agents/ledger.html", agents=agents, stats=service.stats(db), rows=rows, agent=agent)


@router.post("/ledger/{uid}/paid")
def paid(uid: int, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    n, total = service.mark_paid(db, uid, _admin_name(user))
    return redirect(f"{BASE}/ledger", f"Marked {n} orders paid (${total / 100:.2f})" if n else "Nothing unpaid")
