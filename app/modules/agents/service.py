"""Agents: people who order AEWD lines by hand on their own AliExpress accounts.

Pool (AEWD lines whose link is active and hold time passed)
  -> agent reserves (max N at a time, 12h timer, eBay note 'Ordering… : reserved by agent X')
  -> agent enters the AliExpress order #   (line becomes 'Ordered', eBay note 'Ordered with webapp: # by agent X')
  -> agent enters tracking
  -> admin approves (or automatically, for agents with auto-approve) -> tracking uploaded to eBay
  -> ledger: fixed price per order, marked paid when you pay the agent offline.
"""
import re
import threading
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.activity import log_activity
from app.core.models import User
from app.core.security import CurrentUser
from app.core.settings_store import get_setting
from app.core.timeutil import utcnow
from app.modules.agents.models import A, AgentAssignment
from app.modules.aliexpress_map import service as amap
from app.modules.orders import service as orders
from app.modules.orders.models import LineStatus as S, OrderLine

MOD = "agents"
_reserve_lock = threading.Lock()
ALI_ORDER_RE = re.compile(r"^\d{8,25}$")
TRACKING_RE = re.compile(r"^[A-Z0-9]{8,40}$")


class AgentError(ValueError):
    pass


def default_price_cents(db: Session) -> int:
    return round(float(get_setting(db, "agents.default_price")) * 100)


def price_for(db: Session, mapping) -> int:
    if mapping is not None and mapping.agent_price_cents is not None:
        return mapping.agent_price_cents
    return default_price_cents(db)


def _agent_user(db: Session, user: CurrentUser) -> User:
    if user.id is None:
        raise AgentError("The main admin can't reserve orders. Create an agent account under Agents → People.")
    u = db.get(User, user.id)
    if not u or not u.active or u.role != "agent":
        raise AgentError("Only active agent accounts can do this")
    return u


def _own(db: Session, user: CurrentUser, aid: int) -> AgentAssignment:
    a = db.get(AgentAssignment, aid)
    if not a or a.agent_id != user.id:
        raise AgentError("Order not found")
    return a


def _ref(a: AgentAssignment) -> str:
    return a.line.order.ebay_order_id


# ---------------------------------------------------------------- pool
def pool(db: Session) -> list[tuple[OrderLine, object]]:
    from app.modules.orders.models import EbayOrder
    lines = db.scalars(select(OrderLine).join(EbayOrder).where(OrderLine.status == S.AGENT_POOL)
                       .order_by(EbayOrder.created_at_ebay)).all()
    out = []
    for ln in lines:
        m = amap.get_by_sku(db, ln.sku)
        if m is not None and m.status == "active":
            out.append((ln, m))
    return out


def holds(db: Session, agent_id: int) -> int:
    return db.scalar(select(func.count()).select_from(AgentAssignment)
                     .where(AgentAssignment.agent_id == agent_id, AgentAssignment.status == A.RESERVED)) or 0


def reserve(db: Session, user: CurrentUser, line_id: int, ebay) -> AgentAssignment:
    agent = _agent_user(db, user)
    with _reserve_lock:
        limit = int(get_setting(db, "agents.max_holds"))
        if holds(db, agent.id) >= limit:
            raise AgentError(f"You can hold at most {limit} orders at a time. Enter the AliExpress order number "
                             "for one you hold, or release it, first.")
        line = db.get(OrderLine, line_id)
        if line is None or line.status != S.AGENT_POOL:
            raise AgentError("Sorry, this order is no longer available")
        res = amap.resolve(db, line.sku)
        if not res.usable:
            orders.evaluate_line(db, line)
            db.commit()
            raise AgentError("This order's AliExpress link is being checked by the admin. Try another one.")

        # Atomic claim: only one agent can move the line out of the pool.
        claimed = db.execute(update(OrderLine)
                             .where(OrderLine.id == line_id, OrderLine.status == S.AGENT_POOL)
                             .values(status=S.AGENT_RESERVED, status_reason=f"Reserved by {agent.username}")
                             .execution_options(synchronize_session=False)).rowcount
        if claimed != 1:
            db.rollback()
            raise AgentError("Sorry, someone else just reserved this order")
        db.refresh(line)

        try:
            orders.claim_note(db, line, ebay, f"reserved by agent {agent.username}")
        except ValueError:
            db.rollback()
            try:  # eBay says it was already ordered: take it out of the pool for good
                notes = orders.fetch_notes(db, ebay)
                orders.recover_from_note(db, db.get(OrderLine, line_id), notes.get(orders.note_key(line)))
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
            raise AgentError("This order was already handled (see its eBay note). It has been removed from the pool.")
        except Exception as e:  # noqa: BLE001  (eBay unreachable: don't hand out an order we can't lock)
            db.rollback()
            raise AgentError(f"Couldn't reach eBay to lock this order. Try again in a minute. ({str(e)[:120]})")

        hours = float(get_setting(db, "agents.reservation_hours"))
        now = utcnow()
        a = AgentAssignment(line_id=line.id, agent_id=agent.id, status=A.RESERVED,
                            product_url=res.mapping.product_url,
                            variant=res.mapping.variant_label or res.mapping.sku_attr,
                            quantity=line.quantity * res.mapping.quantity_multiplier,
                            price_cents=price_for(db, res.mapping),
                            reserved_at=now, expires_at=now + timedelta(hours=hours))
        db.add(a)
        log_activity(db, MOD, f"{line.order.ebay_order_id}: reserved by {agent.username} for {hours:g}h",
                     ref=line.order.ebay_order_id)
        db.commit()
        return a


def _back_to_pool(db: Session, a: AgentAssignment, ebay, status: str, why: str) -> None:
    line = a.line
    a.status, a.closed_at = status, utcnow()
    if line.status in (S.AGENT_RESERVED, S.PLACED) and line.status != S.SHIPPED:
        try:
            orders.remove_our_note(db, line, ebay)
        except Exception as e:  # noqa: BLE001  (note stays -> next sync flags the line; never a double order)
            a.admin_alert = f"Couldn't remove the eBay note: {e}"[:300]
        line.ali_order_id = line.placed_by = line.placed_at = None
        line.status, line.status_reason = S.NEW, None
        orders.evaluate_line(db, line)
    log_activity(db, MOD, f"{_ref(a)}: {why}", ref=_ref(a))


def release(db: Session, user: CurrentUser, aid: int, ebay) -> None:
    a = _own(db, user, aid)
    if a.status != A.RESERVED:
        raise AgentError("Only orders you haven't ordered yet can be released")
    _back_to_pool(db, a, ebay, A.RELEASED, f"released by {a.agent.username}, back in the pool")
    db.commit()


def expire_due(db: Session, ebay) -> int:
    due = db.scalars(select(AgentAssignment).where(AgentAssignment.status == A.RESERVED,
                                                   AgentAssignment.expires_at < utcnow())).all()
    for a in due:
        _back_to_pool(db, a, ebay, A.EXPIRED,
                      f"{a.agent.username}'s reservation expired without an order number, back in the pool")
        db.commit()
    return len(due)


def check_cancellations(db: Session, ebay) -> int:
    n = 0
    for a in db.scalars(select(AgentAssignment).where(AgentAssignment.status.in_(A.OPEN))).all():
        state = (a.line.order.cancel_state or "NONE_REQUESTED").upper()
        if state in ("NONE_REQUESTED", ""):
            continue
        if a.status == A.RESERVED:
            _back_to_pool(db, a, ebay, A.CANCELLED, f"buyer cancelled on eBay ({state}); reservation ended")
            n += 1
        elif not a.admin_alert or "cancel" not in a.admin_alert.lower():
            msg = f"Buyer asked to cancel on eBay ({state}). Check before paying or shipping."
            a.admin_alert, a.review_note = msg, msg
            log_activity(db, MOD, f"{_ref(a)}: {msg}", "warn", _ref(a))
            n += 1
        db.commit()
    return n


# ---------------------------------------------------------------- agent submissions
def submit_order(db: Session, user: CurrentUser, aid: int, ali_order_id: str, ebay) -> None:
    a = _own(db, user, aid)
    if a.status != A.RESERVED:
        raise AgentError("This order isn't waiting for an AliExpress order number")
    if a.expires_at < utcnow():
        expire_due(db, ebay)
        raise AgentError("Your 12-hour reservation expired, so the order went back to the pool")
    num = re.sub(r"\s", "", ali_order_id or "")
    if not ALI_ORDER_RE.match(num):
        raise AgentError("AliExpress order numbers are digits only (usually 16)")
    used = db.scalar(select(func.count()).select_from(OrderLine)
                     .where(OrderLine.ali_order_id == num, OrderLine.id != a.line_id)) or 0
    used += db.scalar(select(func.count()).select_from(AgentAssignment)
                      .where(AgentAssignment.ali_order_id == num, AgentAssignment.id != a.id,
                             AgentAssignment.status.not_in([A.EXPIRED, A.RELEASED, A.RETURNED]))) or 0
    if used:
        raise AgentError("This AliExpress order number is already used on another order")
    name = a.agent.username
    try:
        orders.mark_ordered(db, a.line, ebay, reference=num, placed_by="agent",
                            note_ref=f"{num} by agent {name}", reason=f"Ordered by agent {name}")
    except ValueError as e:
        raise AgentError(str(e)) from e
    a.ali_order_id, a.ordered_at, a.status = num, utcnow(), A.ORDERED
    log_activity(db, MOD, f"{_ref(a)}: {name} ordered it on AliExpress ({num})", ref=_ref(a))
    db.commit()


def submit_tracking(db: Session, user: CurrentUser, aid: int, number: str, carrier: str, ebay) -> bool:
    """Returns True if it was approved straight away (auto-approve agent)."""
    a = _own(db, user, aid)
    if a.status not in (A.ORDERED, A.NEEDS_FIX):
        raise AgentError("This order isn't waiting for tracking")
    num = re.sub(r"[\s-]", "", number or "").upper()
    carrier = (carrier or "").strip()
    if not TRACKING_RE.match(num):
        raise AgentError("Tracking numbers are 8–40 letters and digits")
    if num == (a.ali_order_id or ""):
        raise AgentError("That's the AliExpress order number, not the tracking number")
    if not 2 <= len(carrier) <= 40:
        raise AgentError("Choose the carrier")
    used = db.scalar(select(func.count()).select_from(OrderLine)
                     .where(OrderLine.tracking_number == num, OrderLine.id != a.line_id)) or 0
    used += db.scalar(select(func.count()).select_from(AgentAssignment)
                      .where(AgentAssignment.tracking_number == num, AgentAssignment.id != a.id,
                             AgentAssignment.status.not_in([A.EXPIRED, A.RELEASED, A.RETURNED]))) or 0
    if used:
        raise AgentError("This tracking number is already used on another order")
    a.tracking_number, a.carrier, a.submitted_at = num, carrier, utcnow()
    a.status, a.review_note = A.SUBMITTED, None
    log_activity(db, MOD, f"{_ref(a)}: {a.agent.username} submitted tracking {num} ({carrier})", ref=_ref(a))
    db.commit()
    if a.agent.auto_approve:
        return approve(db, a, "auto", ebay)
    return False


# ---------------------------------------------------------------- admin review
def approve(db: Session, a: AgentAssignment, reviewer: str, ebay) -> bool:
    if a.status != A.SUBMITTED:
        raise AgentError("Only submitted orders can be approved")
    line = a.line
    if line.status != S.SHIPPED:
        try:
            line.tracking_source = "agent"
            orders.upload_tracking(db, line, ebay, a.tracking_number, a.carrier)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            a = db.get(AgentAssignment, a.id)
            a.admin_alert = f"eBay tracking upload failed: {e}"[:300]
            log_activity(db, MOD, f"{_ref(a)}: approval failed, eBay rejected the tracking: {e}", "error", _ref(a))
            db.commit()
            return False
    a.status, a.reviewed_at, a.reviewed_by, a.closed_at = A.APPROVED, utcnow(), reviewer, utcnow()
    a.admin_alert = None
    log_activity(db, MOD, f"{_ref(a)}: approved ({'automatically' if reviewer == 'auto' else 'by ' + reviewer}); "
                          f"tracking sent to eBay; {a.agent.username} earns ${a.price_cents / 100:.2f}", ref=_ref(a))
    db.commit()
    return True


def request_fix(db: Session, a: AgentAssignment, reviewer: str, note: str) -> None:
    if a.status != A.SUBMITTED:
        raise AgentError("Only submitted orders can be sent back")
    a.status, a.reviewed_by, a.reviewed_at = A.NEEDS_FIX, reviewer, utcnow()
    a.review_note = (note or "").strip() or "Please check the tracking number and carrier."
    a.fix_requests += 1
    log_activity(db, MOD, f"{_ref(a)}: sent back to {a.agent.username}: {a.review_note}", "warn", _ref(a))
    db.commit()


def return_to_pool(db: Session, a: AgentAssignment, reviewer: str, note: str, ebay) -> None:
    if a.status not in A.OPEN:
        raise AgentError("This order is already closed")
    a.review_note = (note or "").strip() or "Returned to the pool by the admin."
    a.reviewed_by, a.reviewed_at = reviewer, utcnow()
    _back_to_pool(db, a, ebay, A.RETURNED, f"returned to the pool by {reviewer} ({a.agent.username}): {a.review_note}")
    db.commit()


def mark_paid(db: Session, agent_id: int, reviewer: str) -> tuple[int, int]:
    rows = db.scalars(select(AgentAssignment).where(AgentAssignment.agent_id == agent_id,
                                                    AgentAssignment.status == A.APPROVED,
                                                    AgentAssignment.paid_at.is_(None))).all()
    now = utcnow()
    for a in rows:
        a.paid_at = now
    total = sum(a.price_cents for a in rows)
    if rows:
        log_activity(db, MOD, f"Marked {len(rows)} orders (${total / 100:.2f}) paid to "
                              f"{rows[0].agent.username} — by {reviewer}")
    db.commit()
    return len(rows), total


def retry_auto_approvals(db: Session, ebay) -> int:
    rows = db.scalars(select(AgentAssignment).join(User, AgentAssignment.agent_id == User.id)
                      .where(AgentAssignment.status == A.SUBMITTED, User.auto_approve.is_(True))).all()
    return sum(approve(db, a, "auto", ebay) for a in rows)


# ---------------------------------------------------------------- people & stats
def create_agent(db: Session, username: str, password: str, auto_approve: bool = False) -> User:
    from app.config import settings
    from app.core.security import check_password_rules, hash_password
    username = username.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username):
        raise AgentError("Username: 3–40 letters, digits, . _ or -")
    if username.lower() == settings.admin_username.lower() or \
            db.scalar(select(User).where(func.lower(User.username) == username.lower())):
        raise AgentError("That username is taken")
    check_password_rules(password)
    u = User(username=username, password_hash=hash_password(password), role="agent", auto_approve=auto_approve)
    db.add(u)
    log_activity(db, MOD, f"Agent account created: {username}")
    db.commit()
    return u


def stats(db: Session) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for a in db.scalars(select(AgentAssignment)).all():
        s = out.setdefault(a.agent_id, {"approved": 0, "open": 0, "fixes": 0, "returned": 0, "expired": 0,
                                        "unpaid": 0, "paid": 0, "unpaid_n": 0})
        s["fixes"] += a.fix_requests
        if a.status == A.APPROVED:
            s["approved"] += 1
            if a.paid_at:
                s["paid"] += a.price_cents
            else:
                s["unpaid"] += a.price_cents
                s["unpaid_n"] += 1
        elif a.status in A.OPEN:
            s["open"] += 1
        elif a.status == A.RETURNED:
            s["returned"] += 1
        elif a.status == A.EXPIRED:
            s["expired"] += 1
    return out
