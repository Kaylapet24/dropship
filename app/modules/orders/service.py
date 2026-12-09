"""Orders: pull eBay orders, map each line to AliExpress via its Custom SKU, and fulfil.

Flow for each line item:
  eBay order ─► SKU matches AENWD\\d+ ? ─► mapping exists & link active ? ─► order ≥ hold hours old ?
      ─► READY ─► (auto mode: placed by the sync job | manual mode: you click "Place order")
      ─► PLACED (AliExpress order # stored) ─► tracking fetched/entered ─► uploaded to eBay ─► SHIPPED
"""
import json
import re
import threading
import time
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.activity import log_activity
from app.core.settings_store import get_setting
from app.core.timeutil import parse_iso, utcnow
from app.integrations.addresses import to_ali_address
from app.integrations.aliexpress import AliApiError
from app.modules.aliexpress_map import service as amap
from app.modules.orders.models import EbayOrder, LineStatus as S, OrderLine

MOD = "orders"
_place_lock = threading.Lock()  # never place two AliExpress orders concurrently


# ---------------------------------------------------------------- import
def parse_sku(sku: str | None, pattern: str) -> str | None:
    s = (sku or "").strip().upper()
    return s if s and re.fullmatch(pattern, s, flags=re.IGNORECASE) else None


def extract_ship_to(raw: dict) -> dict:
    steps = raw.get("fulfillmentStartInstructions") or [{}]
    st = ((steps[0] or {}).get("shippingStep") or {}).get("shipTo") or {}
    ca = st.get("contactAddress") or {}
    return {"full_name": st.get("fullName", ""), "address1": ca.get("addressLine1", ""),
            "address2": ca.get("addressLine2", ""), "city": ca.get("city", ""),
            "state": ca.get("stateOrProvince", ""), "zip": ca.get("postalCode", ""),
            "country": ca.get("countryCode", ""), "phone": (st.get("primaryPhone") or {}).get("phoneNumber", ""),
            "email": st.get("email", "")}


def upsert_order(db: Session, raw: dict) -> tuple[EbayOrder, bool]:
    oid = raw["orderId"]
    o = db.scalar(select(EbayOrder).where(EbayOrder.ebay_order_id == oid))
    created = o is None
    if created:
        o = EbayOrder(ebay_order_id=oid, created_at_ebay=parse_iso(raw.get("creationDate")) or utcnow())
        db.add(o)
    total = ((raw.get("pricingSummary") or {}).get("total") or {})
    if o.buyer_username == REDACTED:  # buyer's eBay account was deleted: never re-import their data
        return o, False
    o.buyer_username = (raw.get("buyer") or {}).get("username")
    o.total, o.currency = total.get("value"), total.get("currency")
    o.payment_status = raw.get("orderPaymentStatus")
    o.fulfillment_status = raw.get("orderFulfillmentStatus")
    o.cancel_state = (raw.get("cancelStatus") or {}).get("cancelState")
    o.ship_to_json = json.dumps(extract_ship_to(raw))
    o.raw_json = json.dumps(raw)
    db.flush()
    existing = {ln.line_item_id: ln for ln in o.lines}
    for li in raw.get("lineItems", []):
        ln = existing.get(li["lineItemId"])
        if ln is None:
            ln = OrderLine(line_item_id=li["lineItemId"], order_id=o.id)
            db.add(ln)
            o.lines.append(ln)
        ln.sku = (li.get("sku") or "").strip() or None
        ln.title = li.get("title")
        ln.quantity = int(li.get("quantity") or 1)
        ln.legacy_item_id = li.get("legacyItemId")
        ln.ebay_line_status = li.get("lineItemFulfillmentStatus")
    if created:
        log_activity(db, MOD, f"Imported eBay order {oid} ({len(o.lines)} line(s))", ref=oid)
    return o, created


def sync_from_ebay(db: Session, ebay) -> int:
    days = float(get_setting(db, "orders.lookback_days"))
    new = 0
    for raw in ebay.iter_orders(utcnow() - timedelta(days=days)):
        _, created = upsert_order(db, raw)
        new += created
    db.flush()
    return new


# ---------------------------------------------------------------- evaluation
def _set(line: OrderLine, status: str, reason: str | None = None) -> None:
    line.status, line.status_reason = status, reason


def evaluate_line(db: Session, line: OrderLine, now=None) -> str:
    """Recompute a non-locked line's status from current data. Returns the status."""
    if line.status in S.LOCKED:
        return line.status
    now = now or utcnow()
    o = line.order
    hold = float(get_setting(db, "orders.hold_hours"))
    pattern = get_setting(db, "orders.sku_pattern")
    line.eligible_at = o.created_at_ebay + timedelta(hours=hold)

    cancel = (o.cancel_state or "NONE_REQUESTED").upper()
    if cancel == "CANCELED":
        _set(line, S.CANCELLED, "Order cancelled on eBay")
    elif cancel not in ("NONE_REQUESTED", ""):
        _set(line, S.CANCEL_REQUESTED, f"eBay cancel state: {o.cancel_state}")
    elif (line.ebay_line_status or "").upper() == "FULFILLED":
        _set(line, S.SKIPPED, "Already marked shipped on eBay")
    elif (o.payment_status or "").upper() != "PAID":
        _set(line, S.AWAITING_PAYMENT, f"eBay payment status: {o.payment_status}")
    elif not (sku := parse_sku(line.sku, pattern) or agent_sku(db, line.sku)):
        extra = f" or {get_setting(db, 'orders.agent_sku_pattern')}" if agents_enabled() else ""
        _set(line, S.INVALID_SKU, f"Custom SKU {line.sku!r} doesn't match {pattern}{extra}")
    else:
        res = amap.resolve(db, sku)
        if res.mapping is None:
            _set(line, S.UNMAPPED, res.reason)
        elif not res.usable:
            _set(line, S.LINK_INACTIVE, res.reason)
        elif now < line.eligible_at:
            _set(line, S.HOLDING, f"Waiting until {hold:g}h after purchase")
        elif agent_sku(db, line.sku):
            _set(line, S.AGENT_POOL, "Waiting for an agent to reserve it")
        else:
            _set(line, S.READY, None)
    return line.status


def agents_enabled() -> bool:
    return "agents" in settings.module_list


def agent_sku(db: Session, sku: str | None) -> str | None:
    """AEWD… lines are ordered by agents by hand, never by the AliExpress API."""
    if not agents_enabled():
        return None
    return parse_sku(sku, get_setting(db, "orders.agent_sku_pattern"))


def evaluate_open_lines(db: Session) -> dict:
    lines = db.scalars(select(OrderLine).where(OrderLine.status.not_in(S.LOCKED))).all()
    counts: dict[str, int] = {}
    now = utcnow()
    for ln in lines:
        st = evaluate_line(db, ln, now)
        counts[st] = counts.get(st, 0) + 1
    db.flush()
    return counts


# ---------------------------------------------------------------- eBay notes (double-order guard)
# Each line gets a My eBay note:  "<pending text>"  while the AliExpress order is being placed,
# then "<done text>: <order #>". Before ordering, the note is read from eBay, so even if this
# server loses its database, a line that already has one of these notes is never ordered again.
# Our note format:  "<marker>[: <reference>][ | <your own earlier note>]"

class NoteReadError(Exception):
    pass


def notes_enabled(db: Session) -> bool:
    return bool(get_setting(db, "orders.ebay_notes_enabled"))


def _writes_notes(db: Session) -> bool:
    # In DRY_RUN with real eBay, notes are read but never written: a fake "Ordered with webapp" note
    # on a real sale would stop it from being ordered once you go live.
    return notes_enabled(db) and (settings.mock_apis or not settings.dry_run)


def _pending_text(db) -> str:
    return get_setting(db, "orders.note_pending_text").strip()


def _done_text(db) -> str:
    return get_setting(db, "orders.note_done_text").strip()


def note_key(line: OrderLine) -> tuple[str, str]:
    return (line.legacy_item_id or "", line.line_item_id)


def classify_note(db: Session, note: str | None) -> str | None:
    n = (note or "").strip()
    if n.startswith(_done_text(db)):
        return "done"
    if n.startswith(_pending_text(db)):
        return "pending"
    return None


def parse_note(db: Session, note: str | None) -> tuple[str | None, str | None, str]:
    """-> (kind, reference, your_own_note)"""
    n = (note or "").strip()
    kind = classify_note(db, n)
    if not kind:
        return None, None, n
    marker = _done_text(db) if kind == "done" else _pending_text(db)
    rest = n[len(marker):]
    head, _, own = rest.partition(" | ")
    ref = head.lstrip(": ").strip() or None
    return kind, ref, own.strip()


def compose_note(marker: str, ref: str | None, own: str) -> str:
    text = marker + (f": {ref}" if ref else "")
    return (text + (f" | {own}" if own else ""))[:255]


def fetch_notes(db: Session, ebay) -> dict[tuple[str, str], str]:
    days = int(float(get_setting(db, "orders.lookback_days"))) + 2
    try:
        return ebay.get_line_notes(min(60, max(days, 7)))
    except Exception as e:  # noqa: BLE001
        raise NoteReadError(str(e)) from e


def recover_from_note(db: Session, line: OrderLine, note: str | None) -> bool:
    """If eBay already carries our note for this line, adopt that state instead of ordering.
    Returns True if the line was taken over from the note."""
    kind, ref, _ = parse_note(db, note)
    if not kind or line.status in (S.PLACED, S.SHIPPED):
        return False
    oid = line.order.ebay_order_id
    if kind == "done":
        number, _, agent = (ref or "").partition(" by agent ")
        line.ali_order_id = line.ali_order_id or number or None
        line.placed_by, line.placed_at = line.placed_by or ("agent" if agent else "ebay-note"), line.placed_at or utcnow()
        line.ebay_note_state = "done"
        _set(line, S.PLACED, "Already ordered (found the eBay note)" + (f" by agent {agent}" if agent else ""))
        log_activity(db, MOD, f"{oid}: {line.sku} already ordered according to its eBay note "
                              f"({ref or 'no order #'}), so it was not ordered again", "warn", oid)
    else:
        line.ebay_note_state = "pending"
        _set(line, S.ERROR, "UNKNOWN RESULT — eBay note says an order was being placed. Check AliExpress, "
                            "then enter the order # or click Retry")
        line.last_error = f"eBay note: {note}"
        log_activity(db, MOD, f"{oid}: {line.sku} has an '{_pending_text(db)}' note on eBay. Not ordering; "
                              "check AliExpress", "error", oid)
    return True


def apply_notes(db: Session, notes: dict) -> int:
    """Called each sync: lines that aren't ordered yet but whose eBay note says otherwise."""
    n = 0
    for ln in db.scalars(select(OrderLine).where(OrderLine.status.not_in(S.LOCKED))).all():
        n += recover_from_note(db, ln, notes.get(note_key(ln)))
    db.flush()
    return n


def write_note(db: Session, line: OrderLine, ebay, marker: str | None, ref: str | None, own: str) -> None:
    item, txn = note_key(line)
    if not item:
        raise RuntimeError("line has no eBay item id, so no note can be written")
    if marker is None:
        ebay.set_line_note(item, txn, own or None)  # restore your own note (or delete ours)
    else:
        ebay.set_line_note(item, txn, compose_note(marker, ref, own))


def _verify_note(db: Session, line: OrderLine, ebay, want: str, tries: int = 3, wait_s: float = 2.0) -> bool:
    for i in range(tries):
        try:
            if classify_note(db, fetch_notes(db, ebay).get(note_key(line))) == want:
                return True
        except NoteReadError:
            pass
        if i < tries - 1 and wait_s:
            time.sleep(wait_s)
    return False


def retry_note_updates(db: Session, ebay) -> int:
    """Write 'Ordered with webapp' on ordered lines where that failed earlier."""
    if not _writes_notes(db):
        return 0
    lines = db.scalars(select(OrderLine).where(OrderLine.status.in_([S.PLACED, S.SHIPPED]),
                                               OrderLine.ebay_note_state.in_(["pending", "todo"]))).all()
    if not lines:
        return 0
    try:
        notes = fetch_notes(db, ebay)
    except NoteReadError:
        return 0
    fixed = 0
    for ln in lines:
        _, _, own = parse_note(db, notes.get(note_key(ln)))
        try:
            write_note(db, ln, ebay, _done_text(db), ln.ali_order_id, own)
            ln.ebay_note_state, ln.ebay_note_error = "done", None
            fixed += 1
        except Exception as e:  # noqa: BLE001
            ln.ebay_note_error = str(e)[:300]
        db.commit()
    return fixed


# ---------------------------------------------------------------- placing
def place_line(db: Session, line: OrderLine, ali, ebay=None, placed_by: str = "auto",
               notes: dict | None = None) -> bool:
    """Place the AliExpress order for one READY line. Commits its own progress so a
    crash mid-call can never lead to a silent double order."""
    with _place_lock:
        db.refresh(line)
        if line.status != S.READY:
            return False
        o = line.order
        ref = o.ebay_order_id
        mapping = amap.get_by_sku(db, line.sku)
        if mapping is None:
            _set(line, S.UNMAPPED, "Mapping was removed")
            db.commit()
            return False

        # 1) eBay note check: never order a line that eBay says was already (being) ordered.
        own_note = ""
        if notes_enabled(db):
            if ebay is None:
                raise RuntimeError("place_line needs the eBay client when eBay notes are enabled")
            if not line.legacy_item_id:
                _set(line, S.ERROR, "No eBay item id on this line, so the eBay note check can't run")
                db.commit()
                return False
            try:
                current = (notes if notes is not None else fetch_notes(db, ebay)).get(note_key(line))
            except NoteReadError as e:
                _set(line, S.READY, f"Waiting: couldn't read eBay notes ({str(e)[:150]}). Will retry.")
                db.commit()
                return False
            if recover_from_note(db, line, current):
                db.commit()
                return False
            own_note = (current or "").strip()

        if get_setting(db, "orders.recheck_before_place"):
            res = amap.check_mapping(db, mapping, ali)
            if mapping.status != "active":
                _set(line, S.LINK_INACTIVE, f"Pre-order link check failed: {res.reason}")
                db.commit()
                return False

        address, missing = to_ali_address(o.ship_to, get_setting(db, "orders.fallback_phone"))
        if missing:
            _set(line, S.ERROR, f"Shipping address incomplete: missing {', '.join(missing)}")
            line.last_error = line.status_reason
            log_activity(db, MOD, f"{ref}: cannot order {line.sku} — {line.status_reason}", "error", ref)
            db.commit()
            return False

        # 2) Write "Ordering from Aliexpress with webapp" and prove eBay shows it, BEFORE ordering.
        if _writes_notes(db):
            try:
                write_note(db, line, ebay, _pending_text(db), None, own_note)
            except Exception as e:  # noqa: BLE001  (nothing ordered yet: safe to try again next sync)
                _set(line, S.READY, f"Waiting: couldn't write the eBay note ({str(e)[:150]}). Will retry.")
                line.ebay_note_error = str(e)[:300]
                db.commit()
                return False
            if not _verify_note(db, line, ebay, "pending"):
                try:
                    write_note(db, line, ebay, None, None, own_note)
                except Exception:  # noqa: BLE001
                    pass
                _set(line, S.ERROR, "Not ordered: the eBay note was written but couldn't be read back, so "
                                    "the double-order guard can't be trusted for this line")
                line.last_error = line.status_reason
                log_activity(db, MOD, f"{ref}: {line.status_reason}", "error", ref)
                db.commit()
                return False
            line.ebay_note_state = "pending"

        qty = line.quantity * mapping.quantity_multiplier
        line.ali_product_id, line.ali_sku_attr, line.ali_quantity = mapping.product_id, mapping.sku_attr, qty
        _set(line, S.PLACING, f"Started {utcnow():%Y-%m-%d %H:%M} UTC")
        line.attempts += 1
        db.commit()  # persist 'placing' BEFORE calling AliExpress

        try:
            if settings.dry_run and not settings.mock_apis:
                ids = [f"DRYRUN-{line.id}-{int(time.time())}"]
            else:
                ids = ali.place_order(
                    product_id=mapping.product_id, sku_attr=mapping.sku_attr, quantity=qty, address=address,
                    shipping_method=mapping.shipping_method or get_setting(db, "orders.default_shipping_method"),
                    memo=get_setting(db, "orders.ali_order_memo"))
        except AliApiError as e:
            # AliExpress explicitly rejected it: nothing was created, safe to retry -> remove our note.
            _set(line, S.ERROR, f"AliExpress rejected the order: {e}")
            line.last_error = str(e)
            if line.ebay_note_state == "pending":
                try:
                    write_note(db, line, ebay, None, None, own_note)
                    line.ebay_note_state = None
                except Exception as ne:  # noqa: BLE001
                    line.ebay_note_error = f"couldn't remove 'ordering' note: {ne}"[:300]
            log_activity(db, MOD, f"{ref}: AliExpress rejected {line.sku}: {e}", "error", ref)
            db.commit()
            return False
        except Exception as e:  # noqa: BLE001  (network / unknown -> outcome unknown; note stays 'Ordering…')
            _set(line, S.ERROR, "UNKNOWN RESULT — check your AliExpress orders before retrying")
            line.last_error = f"{type(e).__name__}: {e}"
            log_activity(db, MOD, f"{ref}: unknown result placing {line.sku} ({e}). Verify on AliExpress!",
                         "error", ref)
            db.commit()
            return False

        line.ali_order_id = ",".join(ids)
        line.placed_at, line.placed_by, line.last_error = utcnow(), placed_by, None
        _set(line, S.PLACED, None)
        log_activity(db, MOD, f"{ref}: placed AliExpress order {line.ali_order_id} for {line.sku} ×{qty}"
                     + (" (dry run)" if settings.dry_run and not settings.mock_apis else ""), ref=ref)
        db.commit()

        # 3) "Ordered with webapp: <order #>". If this fails, the sync job keeps retrying it.
        if _writes_notes(db):
            try:
                write_note(db, line, ebay, _done_text(db), line.ali_order_id, own_note)
                line.ebay_note_state, line.ebay_note_error = "done", None
            except Exception as e:  # noqa: BLE001
                line.ebay_note_error = f"couldn't write 'ordered' note (will retry): {e}"[:300]
                log_activity(db, MOD, f"{ref}: {line.ebay_note_error}", "warn", ref)
            db.commit()
        return True


def place_ready_lines(db: Session, ali, ebay=None, notes: dict | None = None, limit: int = 50) -> int:
    ids = db.scalars(select(OrderLine.id).where(OrderLine.status == S.READY).limit(limit)).all()
    n = 0
    for lid in ids:
        n += place_line(db, db.get(OrderLine, lid), ali, ebay, "auto", notes)
    return n


def mark_ordered(db: Session, line: OrderLine, ebay, reference: str = "", placed_by: str = "marked",
                 note_ref: str | None = None, reason: str = "Marked as ordered manually") -> None:
    """You ordered this line yourself (any supplier). Records it, writes 'Ordered with webapp' on eBay,
    and moves it to 'Ordered' so tracking can be uploaded."""
    if line.status in (S.PLACED, S.SHIPPED, S.PLACING):
        raise ValueError("This line is already ordered")
    reference = (reference or "").strip()[:190]
    line.ali_order_id = reference or line.ali_order_id
    line.placed_by, line.placed_at, line.last_error = placed_by, utcnow(), None
    _set(line, S.PLACED, reason)
    oid = line.order.ebay_order_id
    log_activity(db, MOD, f"{oid}: {line.sku or line.title} marked as ordered"
                          + (f" ({note_ref or reference})" if (note_ref or reference) else ""), ref=oid)
    if _writes_notes(db):
        line.ebay_note_state = "todo"
        try:
            own = parse_note(db, fetch_notes(db, ebay).get(note_key(line)))[2]
            write_note(db, line, ebay, _done_text(db), (note_ref or reference or None), own)
            line.ebay_note_state, line.ebay_note_error = "done", None
        except Exception as e:  # noqa: BLE001
            line.ebay_note_error = f"couldn't write 'ordered' note (will retry): {e}"[:300]
    db.flush()


def claim_note(db: Session, line: OrderLine, ebay, ref: str) -> None:
    """Write the 'Ordering…' note for a line someone is about to order by hand (agent reservation).
    Raises ValueError if eBay already carries one of our notes for it."""
    if not notes_enabled(db):
        return
    current = fetch_notes(db, ebay).get(note_key(line))
    if classify_note(db, current):
        raise ValueError(f"eBay note says this was already ordered or is being ordered: {current}")
    if _writes_notes(db):
        write_note(db, line, ebay, _pending_text(db), ref, (current or "").strip())
        line.ebay_note_state = "pending"


def remove_our_note(db: Session, line: OrderLine, ebay) -> None:
    """Take our 'Ordering…'/'Ordered…' note off a line (your own note text is kept)."""
    if _writes_notes(db) and line.ebay_note_state in ("pending", "done", "todo"):
        own = parse_note(db, fetch_notes(db, ebay).get(note_key(line)))[2]
        write_note(db, line, ebay, None, None, own)
    line.ebay_note_state = None


def clear_pending_note(db: Session, line: OrderLine, ebay) -> None:
    """Used by Retry after you confirmed on AliExpress that nothing was ordered."""
    if line.ebay_note_state != "pending" or not _writes_notes(db):
        line.ebay_note_state = None
        return
    own = parse_note(db, fetch_notes(db, ebay).get(note_key(line)))[2]
    write_note(db, line, ebay, None, None, own)
    line.ebay_note_state = None


# ---------------------------------------------------------------- tracking
def fetch_tracking(db: Session, line: OrderLine, ali) -> str | None:
    """Ask AliExpress for the tracking number of a placed line (does NOT upload to eBay)."""
    if not line.ali_order_id or line.ali_order_id.startswith("DRYRUN"):
        return None
    info = ali.get_order(line.ali_order_id.split(",")[0])
    line.ali_order_status = info.status
    if info.tracking and not line.tracking_uploaded_at:
        num, service = info.tracking[0]
        if num != line.tracking_number:
            line.tracking_number, line.tracking_source = num, "aliexpress"
            line.tracking_carrier = line.tracking_carrier or guess_carrier(num, service, db)
            log_activity(db, MOD, f"{line.order.ebay_order_id}: AliExpress tracking {num} ({service})",
                         ref=line.order.ebay_order_id)
        return num
    return None


def guess_carrier(tracking: str, service: str, db: Session) -> str:
    t = tracking.upper()
    if re.fullmatch(r"9[2-5]\d{18,24}", t):
        return "USPS"
    if t.startswith("1Z"):
        return "UPS"
    if t.startswith("YT"):
        return "YunExpress"
    if t.startswith(("LP", "CN", "CAINIAO")) or "CAINIAO" in (service or "").upper():
        return "Cainiao"
    return get_setting(db, "orders.default_carrier")


def upload_tracking(db: Session, line: OrderLine, ebay, number: str, carrier: str) -> str:
    number, carrier = number.strip(), carrier.strip()
    if not number or not carrier:
        raise ValueError("Tracking number and carrier are both required")
    o = line.order
    if settings.dry_run and not settings.mock_apis:
        fid = "DRYRUN"
    else:
        fid = ebay.upload_tracking(o.ebay_order_id, [(line.line_item_id, line.quantity)], number, carrier, utcnow())
    line.tracking_number, line.tracking_carrier = number, carrier
    line.tracking_source = line.tracking_source or "manual"
    line.tracking_uploaded_at, line.ebay_fulfillment_id = utcnow(), fid
    _set(line, S.SHIPPED, None)
    log_activity(db, MOD, f"{o.ebay_order_id}: uploaded tracking {number} ({carrier}) to eBay"
                 + (" (dry run)" if fid == "DRYRUN" else ""), ref=o.ebay_order_id)
    db.flush()
    return fid


# ---------------------------------------------------------------- eBay account deletion
REDACTED = "[deleted eBay user]"


def delete_ebay_user(db: Session, username: str, user_id: str) -> int:
    """Erase a buyer's personal data (name, address, phone, email, username, raw payload).
    Keeps the business record: order ids, SKUs, AliExpress order #, tracking."""
    if not username:
        return 0
    orders = db.scalars(select(EbayOrder).where(EbayOrder.buyer_username == username)).all()
    for o in orders:
        o.buyer_username = REDACTED
        o.ship_to_json = json.dumps({"redacted": True})
        o.raw_json = json.dumps({"orderId": o.ebay_order_id, "redacted": True})
        for ln in o.lines:
            if ln.status not in S.LOCKED:  # nothing to ship to any more
                _set(ln, S.SKIPPED, "Buyer's eBay account was deleted; personal data erased")
        log_activity(db, MOD, f"{o.ebay_order_id}: buyer personal data erased (eBay account deletion)",
                     ref=o.ebay_order_id)
    db.flush()
    return len(orders)


# ---------------------------------------------------------------- jobs
def job_sync_and_fulfill(db: Session, ebay, ali) -> str:
    parts = []
    try:
        new = sync_from_ebay(db, ebay)
        db.commit()
        parts.append(f"{new} new orders")
    except Exception as e:  # noqa: BLE001 - keep going: evaluation/fulfilment still useful
        db.rollback()
        log_activity(db, MOD, f"eBay sync failed: {e}", "error")
        db.commit()
        parts.append(f"eBay sync FAILED ({str(e)[:120]})")
    counts = evaluate_open_lines(db)
    db.commit()

    notes = None
    if notes_enabled(db):
        try:
            notes = fetch_notes(db, ebay)
            recovered = apply_notes(db, notes)
            db.commit()
            if recovered:
                parts.append(f"{recovered} taken from eBay notes")
            counts = evaluate_open_lines(db)
            db.commit()
            fixed = retry_note_updates(db, ebay)
            if fixed:
                parts.append(f"{fixed} eBay notes updated")
        except NoteReadError as e:
            log_activity(db, MOD, f"Couldn't read eBay notes, so nothing is ordered this round: {e}", "error")
            db.commit()
            parts.append("eBay notes UNREADABLE (no orders placed)")
    parts.append(f"{counts.get(S.READY, 0)} ready, {counts.get(S.HOLDING, 0)} holding")
    if get_setting(db, "orders.fulfillment_mode") != "auto":
        parts.append("manual mode")
    elif notes_enabled(db) and notes is None:
        pass  # guard couldn't run: don't order
    else:
        parts.append(f"{place_ready_lines(db, ali, ebay, notes)} placed")
    return ", ".join(parts)


def job_fetch_tracking(db: Session, ali, ebay) -> str:
    lines = db.scalars(select(OrderLine).where(OrderLine.status == S.PLACED)).all()
    found = uploaded = 0
    for ln in lines:
        try:
            if fetch_tracking(db, ln, ali):
                found += 1
                if get_setting(db, "orders.auto_upload_tracking") and ln.tracking_carrier:
                    upload_tracking(db, ln, ebay, ln.tracking_number, ln.tracking_carrier)
                    uploaded += 1
            db.commit()
        except (AliApiError, httpx.HTTPError) as e:
            db.rollback()
            ln.last_error = f"tracking lookup: {e}"
            db.commit()
    return f"checked {len(lines)} placed lines, {found} with tracking, {uploaded} uploaded"
