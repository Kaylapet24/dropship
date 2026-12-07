from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.activity import log_activity
from app.core.models import ActivityLog
from app.core.settings_store import get_setting, set_setting
from app.core.web import redirect, render
from app.db import get_db
from app.integrations.aliexpress import AliApiError
from app.integrations.clients import get_ali, get_ebay
from app.modules.orders import service
from app.modules.orders.models import EbayOrder, LineStatus as S, OrderLine

router = APIRouter()
BASE = "/orders"


@router.get("")
def index(request: Request, status: str = "", q: str = "", db: Session = Depends(get_db)):
    stmt = select(OrderLine).join(EbayOrder)
    if status:
        stmt = stmt.where(OrderLine.status == status)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(EbayOrder.ebay_order_id.ilike(like), OrderLine.sku.ilike(like),
                              OrderLine.ali_order_id.ilike(like), OrderLine.tracking_number.ilike(like),
                              EbayOrder.buyer_username.ilike(like), OrderLine.title.ilike(like)))
    stmt = stmt.order_by(EbayOrder.created_at_ebay.desc(), OrderLine.id).limit(500)
    counts = dict(db.execute(select(OrderLine.status, func.count()).group_by(OrderLine.status)).all())
    jobs = {j["id"]: j for j in request.app.state.jobs.status()}
    return render(request, "orders/index.html", lines=list(db.scalars(stmt)), counts=counts, S=S,
                  status=status, q=q, mode=get_setting(db, "orders.fulfillment_mode"),
                  hold=get_setting(db, "orders.hold_hours"),
                  default_carrier=get_setting(db, "orders.default_carrier"),
                  sync_job=jobs.get("orders.sync_and_fulfill"))


@router.post("/mode")
def set_mode(mode: str = Form(...), db: Session = Depends(get_db)):
    if mode not in ("auto", "manual"):
        return redirect(BASE, "Invalid mode", error=True)
    set_setting(db, "orders.fulfillment_mode", mode)
    log_activity(db, service.MOD, f"Fulfillment mode set to {mode.upper()}")
    return redirect(BASE, f"Fulfillment mode: {mode.upper()}")


@router.post("/sync")
def sync_now(request: Request):
    request.app.state.jobs.run_in_background("orders.sync_and_fulfill")
    return redirect(BASE, "Sync started — refresh in a few seconds")


@router.get("/{order_id}")
def detail(request: Request, order_id: str, db: Session = Depends(get_db)):
    o = db.scalar(select(EbayOrder).where(EbayOrder.ebay_order_id == order_id))
    if not o:
        return redirect(BASE, "Order not found", error=True)
    log = db.scalars(select(ActivityLog).where(ActivityLog.ref == order_id)
                     .order_by(ActivityLog.ts.desc()).limit(50)).all()
    return render(request, "orders/detail.html", o=o, S=S, log=log,
                  default_carrier=get_setting(db, "orders.default_carrier"))


def _back(line: OrderLine, request: Request) -> str:
    ref = request.headers.get("referer") or ""
    return f"{BASE}/{line.order.ebay_order_id}" if f"{BASE}/" in ref else BASE


@router.post("/line/{lid}/place")
def place(request: Request, lid: int, db: Session = Depends(get_db)):
    line = db.get(OrderLine, lid)
    service.evaluate_line(db, line)
    if line.status != S.READY:
        return redirect(_back(line, request), f"Not ready: {S.LABELS[line.status][0]} — {line.status_reason or ''}",
                        error=True)
    ok = service.place_line(db, line, get_ali(db), get_ebay(), placed_by="manual")
    db.refresh(line)
    if ok:
        return redirect(_back(line, request), f"AliExpress order placed: {line.ali_order_id}")
    return redirect(_back(line, request), line.status_reason or "Order not placed", error=True)


@router.post("/line/{lid}/retry")
def retry(request: Request, lid: int, db: Session = Depends(get_db)):
    """Unlock an errored/skipped line so it's re-evaluated (and placed again if auto).
    If eBay carries our 'Ordering…' note, it is removed first (you confirmed nothing was ordered)."""
    line = db.get(OrderLine, lid)
    if line.ali_order_id:
        return redirect(_back(line, request), "This line already has an AliExpress order", error=True)
    try:
        service.clear_pending_note(db, line, get_ebay())
    except Exception as e:  # noqa: BLE001
        return redirect(_back(line, request), f"Couldn't remove the eBay 'ordering' note: {e}", error=True)
    line.status, line.status_reason = S.NEW, None
    service.evaluate_line(db, line)
    log_activity(db, service.MOD, f"{line.order.ebay_order_id}: {line.sku} reset for retry → {line.status}",
                 ref=line.order.ebay_order_id)
    return redirect(_back(line, request), f"Re-evaluated: {S.LABELS[line.status][0]}")


@router.post("/line/{lid}/mark-ordered")
def mark_ordered(request: Request, lid: int, reference: str = Form(""), db: Session = Depends(get_db)):
    """You ordered this line yourself: record it, note it on eBay, then upload tracking."""
    line = db.get(OrderLine, lid)
    try:
        service.mark_ordered(db, line, get_ebay(), reference)
    except ValueError as e:
        return redirect(_back(line, request), str(e), error=True)
    msg = "Marked as ordered. Upload the tracking number when you have it."
    if line.ebay_note_error:
        msg += f" (eBay note not written yet, will retry: {line.ebay_note_error[:120]})"
    return redirect(_back(line, request), msg, error=bool(line.ebay_note_error))


@router.post("/line/{lid}/skip")
def skip(request: Request, lid: int, db: Session = Depends(get_db)):
    line = db.get(OrderLine, lid)
    line.status, line.status_reason = S.SKIPPED, "Skipped manually (handle outside this system)"
    log_activity(db, service.MOD, f"{line.order.ebay_order_id}: {line.sku} skipped manually",
                 ref=line.order.ebay_order_id)
    return redirect(_back(line, request), "Line skipped")


@router.post("/line/{lid}/ali-order")
def set_ali_order(request: Request, lid: int, ali_order_id: str = Form(...), db: Session = Depends(get_db)):
    """Record an AliExpress order placed by hand (e.g. after an UNKNOWN RESULT error)."""
    line = db.get(OrderLine, lid)
    try:
        service.mark_ordered(db, line, get_ebay(), ali_order_id, placed_by="manual-entry")
    except ValueError as e:
        return redirect(_back(line, request), str(e), error=True)
    return redirect(_back(line, request), "AliExpress order number saved")


@router.post("/line/{lid}/fetch-tracking")
def fetch_tracking(request: Request, lid: int, db: Session = Depends(get_db)):
    line = db.get(OrderLine, lid)
    try:
        num = service.fetch_tracking(db, line, get_ali(db))
    except AliApiError as e:
        return redirect(_back(line, request), f"AliExpress: {e}", error=True)
    if num:
        return redirect(_back(line, request), f"Tracking found: {num} — review the carrier and click Upload to eBay")
    return redirect(_back(line, request), f"No tracking yet (AliExpress status: {line.ali_order_status or 'unknown'})")


@router.post("/line/{lid}/tracking")
def upload_tracking(request: Request, lid: int, tracking_number: str = Form(...), carrier: str = Form(...),
                    db: Session = Depends(get_db)):
    line = db.get(OrderLine, lid)
    try:
        service.upload_tracking(db, line, get_ebay(), tracking_number, carrier)
    except Exception as e:  # noqa: BLE001
        return redirect(_back(line, request), f"Tracking upload failed: {e}", error=True)
    return redirect(_back(line, request), f"Tracking {tracking_number} uploaded to eBay")
