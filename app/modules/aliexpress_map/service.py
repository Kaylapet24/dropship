"""AliExpress Map: which AliExpress product fulfils which eBay Custom SKU, and is it still alive?

Public API for other modules (keep stable):
    resolve(db, custom_sku) -> Resolution
    check_mapping(db, mapping, ali) -> ProductCheck
    get_by_sku(db, custom_sku) -> AliMapping | None
"""
import csv
import io
import re
import time
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.activity import log_activity
from app.core.settings_store import get_setting
from app.core.timeutil import utcnow
from app.integrations.aliexpress import ProductCheck
from app.modules.aliexpress_map.models import (ACTIVE, NEEDS_REMAP, PAUSED, UNCHECKED, AliMapping,
                                               AliMappingEvent)

MOD = "aliexpress_map"


@dataclass
class Resolution:
    mapping: AliMapping | None
    usable: bool
    reason: str


def normalize_sku(sku: str) -> str:
    return (sku or "").strip().upper()


def parse_product_id(text: str) -> str | None:
    """Accepts a full AliExpress URL (any domain/locale) or a bare product id."""
    text = (text or "").strip()
    m = re.search(r"/item/(?:[^/]*/)?(\d{6,})\.html", text) or re.search(r"(?:productId|product_id)=(\d{6,})", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{6,}", text):
        return text
    return None


def product_url(pid: str) -> str:
    return f"https://www.aliexpress.com/item/{pid}.html"


def get_by_sku(db: Session, custom_sku: str) -> AliMapping | None:
    return db.scalar(select(AliMapping).where(AliMapping.custom_sku == normalize_sku(custom_sku)))


def resolve(db: Session, custom_sku: str) -> Resolution:
    m = get_by_sku(db, custom_sku)
    if m is None:
        return Resolution(None, False, f"No AliExpress mapping for {normalize_sku(custom_sku)}")
    if m.status == ACTIVE:
        return Resolution(m, True, "")
    reasons = {NEEDS_REMAP: f"Link needs remapping: {m.status_reason or ''}".strip(),
               UNCHECKED: "Link not verified yet (will be checked shortly)",
               PAUSED: "Mapping is paused"}
    return Resolution(m, False, reasons.get(m.status, m.status))


def _event(db, m: AliMapping, event: str, detail: str = "") -> None:
    db.add(AliMappingEvent(mapping_id=m.id, event=event, detail=detail))


def upsert_mapping(db: Session, *, custom_sku: str, link: str, sku_attr: str | None = None,
                   variant_label: str | None = None, quantity_multiplier: int = 1,
                   shipping_method: str | None = None, notes: str | None = None,
                   agent_price: str | float | None = None) -> AliMapping:
    sku = normalize_sku(custom_sku)
    pid = parse_product_id(link)
    if not sku:
        raise ValueError("Custom SKU is required")
    if not pid:
        raise ValueError(f"Could not find an AliExpress product id in {link!r}")
    m = get_by_sku(db, sku)
    if m is None:
        m = AliMapping(custom_sku=sku, product_id=pid)
        db.add(m)
        db.flush()
        _event(db, m, "created", f"product {pid}")
        log_activity(db, MOD, f"Mapped {sku} → {pid}", ref=sku)
    elif m.product_id != pid or (m.sku_attr or "") != (sku_attr or ""):
        _event(db, m, "relinked", f"{m.product_id} [{m.sku_attr or '-'}] → {pid} [{sku_attr or '-'}]")
        log_activity(db, MOD, f"Relinked {sku}: {m.product_id} → {pid}", ref=sku)
    if m.product_id != pid or (m.sku_attr or "") != (sku_attr or "") or m.status == NEEDS_REMAP:
        m.status, m.status_reason, m.consecutive_errors, m.flagged_at = UNCHECKED, None, 0, None
    m.product_id = pid
    m.product_url = link if link.startswith("http") else product_url(pid)
    m.sku_attr = (sku_attr or "").strip() or None
    m.variant_label = (variant_label or "").strip() or None
    m.quantity_multiplier = max(1, int(quantity_multiplier or 1))
    m.shipping_method = (shipping_method or "").strip() or None
    m.notes = notes
    m.agent_price_cents = parse_money(agent_price)
    db.flush()
    return m


def parse_money(value) -> int | None:
    """'4.50' / '$4.5' / 4.5 -> 450 cents. Blank -> None."""
    if value is None:
        return None
    txt = str(value).strip().replace("$", "").replace(",", "")
    if not txt:
        return None
    try:
        cents = round(float(txt) * 100)
    except ValueError as e:
        raise ValueError(f"Invalid price {value!r}") from e
    if cents < 0:
        raise ValueError("Price can't be negative")
    return cents


def check_mapping(db: Session, m: AliMapping, ali) -> ProductCheck:
    """Check one link and update its status. Transient API errors don't flip a
    mapping unless they repeat `max_errors` times in a row."""
    res: ProductCheck = ali.check_product(m.product_id, m.sku_attr)
    now = utcnow()
    m.last_checked_at = now
    if m.status == PAUSED:
        m.status_reason = f"(paused) last check: {res.state} {res.reason}".strip()
        return res

    if res.state == "active":
        if m.status == NEEDS_REMAP:
            _event(db, m, "restored", "Link is live again")
            log_activity(db, MOD, f"{m.custom_sku}: link {m.product_id} is live again", ref=m.custom_sku)
        m.status, m.status_reason, m.consecutive_errors = ACTIVE, None, 0
        m.last_active_at, m.flagged_at = now, None
        m.title = res.title or m.title
        m.last_price = res.price or m.last_price
        m.last_stock = res.stock
    elif res.state == "inactive":
        _flag(db, m, res.reason)
    else:
        m.consecutive_errors += 1
        max_errors = int(get_setting(db, "aliexpress_map.max_errors"))
        m.status_reason = f"Check error ({m.consecutive_errors}/{max_errors}): {res.reason}"
        if m.consecutive_errors >= max_errors:
            _flag(db, m, f"{max_errors} failed checks in a row: {res.reason}")
    db.flush()
    return res


def _flag(db, m: AliMapping, reason: str) -> None:
    if m.status != NEEDS_REMAP:
        m.flagged_at = utcnow()
        _event(db, m, "flagged", reason)
        log_activity(db, MOD, f"{m.custom_sku}: link {m.product_id} needs remapping — {reason}",
                     level="warn", ref=m.custom_sku)
    m.status, m.status_reason = NEEDS_REMAP, reason


def due_mappings(db: Session, limit: int) -> list[AliMapping]:
    days = float(get_setting(db, "aliexpress_map.check_interval_days"))
    cutoff = utcnow() - timedelta(days=days)
    q = (select(AliMapping)
         .where(AliMapping.status != PAUSED)
         .where(or_(AliMapping.last_checked_at.is_(None), AliMapping.last_checked_at < cutoff,
                    AliMapping.status == UNCHECKED))
         .order_by(AliMapping.last_checked_at.is_not(None), AliMapping.last_checked_at)
         .limit(limit))
    return list(db.scalars(q))


def run_due_checks(db: Session, ali, pause_s: float = 0.4) -> dict:
    batch = int(get_setting(db, "aliexpress_map.batch_size"))
    counts = {"active": 0, "inactive": 0, "error": 0}
    for m in due_mappings(db, batch):
        res = check_mapping(db, m, ali)
        counts[res.state] = counts.get(res.state, 0) + 1
        db.commit()
        if pause_s:
            time.sleep(pause_s)
    return counts


# ---------- CSV ----------
CSV_FIELDS = ["custom_sku", "aliexpress_link", "sku_attr", "variant_label", "quantity_multiplier",
              "shipping_method", "notes", "agent_price", "status", "status_reason", "last_checked_at"]


def export_csv(db: Session) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_FIELDS)
    for m in db.scalars(select(AliMapping).order_by(AliMapping.custom_sku)):
        w.writerow([m.custom_sku, m.product_url, m.sku_attr or "", m.variant_label or "", m.quantity_multiplier,
                    m.shipping_method or "", m.notes or "",
                    f"{m.agent_price_cents / 100:.2f}" if m.agent_price_cents is not None else "", m.status, m.status_reason or "",
                    m.last_checked_at.isoformat() if m.last_checked_at else ""])
    return buf.getvalue()


def import_csv(db: Session, text: str) -> tuple[int, list[str]]:
    """Columns: custom_sku, aliexpress_link (or product_id) [, sku_attr, variant_label,
    quantity_multiplier, shipping_method, notes]. Existing SKUs are updated."""
    n, errors = 0, []
    for i, row in enumerate(csv.DictReader(io.StringIO(text.lstrip("﻿"))), start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        try:
            upsert_mapping(db, custom_sku=row.get("custom_sku", ""),
                           link=row.get("aliexpress_link") or row.get("product_url") or row.get("product_id", ""),
                           sku_attr=row.get("sku_attr"), variant_label=row.get("variant_label"),
                           quantity_multiplier=int(row.get("quantity_multiplier") or 1),
                           shipping_method=row.get("shipping_method"), notes=row.get("notes") or None,
                           agent_price=row.get("agent_price"))
            n += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"Row {i}: {e}")
    return n, errors
