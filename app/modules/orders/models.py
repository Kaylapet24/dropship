import json
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timeutil import utcnow
from app.db import Base


class LineStatus:
    """Lifecycle of one eBay line item.

    Re-evaluated on every sync:   awaiting_payment, cancel_requested, invalid_sku, unmapped,
                                  link_inactive, holding, ready
    Locked (only changed by an action): placing, placed, shipped, error, cancelled, skipped
    """
    NEW = "new"
    AWAITING_PAYMENT = "awaiting_payment"
    CANCEL_REQUESTED = "cancel_requested"
    INVALID_SKU = "invalid_sku"
    UNMAPPED = "unmapped"
    LINK_INACTIVE = "link_inactive"
    HOLDING = "holding"
    READY = "ready"
    AGENT_POOL = "agent_pool"            # AEWD line, checks passed: waiting for an agent to reserve it
    AGENT_RESERVED = "agent_reserved"    # an agent holds it (12h timer) — managed by the Agents module
    PLACING = "placing"
    PLACED = "placed"
    SHIPPED = "shipped"
    ERROR = "error"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"

    LOCKED = {PLACING, PLACED, SHIPPED, ERROR, CANCELLED, SKIPPED, AGENT_RESERVED}
    LABELS = {
        NEW: ("New", ""), AWAITING_PAYMENT: ("Awaiting payment", "b-warn"),
        CANCEL_REQUESTED: ("Cancel requested", "b-warn"), INVALID_SKU: ("No AENWD SKU", "b-bad"),
        UNMAPPED: ("Not mapped", "b-bad"), LINK_INACTIVE: ("Link inactive", "b-bad"),
        HOLDING: ("Holding", "b-info"), READY: ("Ready to order", "b-warn"), PLACING: ("Placing…", "b-info"),
        PLACED: ("Ordered on AliExpress", "b-ok"), SHIPPED: ("Tracking uploaded", "b-ok"),
        ERROR: ("Error", "b-bad"), CANCELLED: ("Cancelled", ""), SKIPPED: ("Skipped", ""),
        AGENT_POOL: ("In agent pool", "b-info"), AGENT_RESERVED: ("Reserved by agent", "b-warn"),
    }
    TABS = [READY, AGENT_POOL, AGENT_RESERVED, HOLDING, UNMAPPED, LINK_INACTIVE, INVALID_SKU, ERROR, PLACED, SHIPPED,
            AWAITING_PAYMENT, CANCEL_REQUESTED, CANCELLED, SKIPPED]


class EbayOrder(Base):
    __tablename__ = "ebay_orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ebay_order_id: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    created_at_ebay: Mapped[datetime] = mapped_column(DateTime, index=True)
    buyer_username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    total: Mapped[str | None] = mapped_column(String(20), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(5), nullable=True)
    payment_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    fulfillment_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    cancel_state: Mapped[str | None] = mapped_column(String(30), nullable=True)
    ship_to_json: Mapped[str] = mapped_column(Text, default="{}")
    raw_json: Mapped[str] = mapped_column(Text, default="{}")
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    lines: Mapped[list["OrderLine"]] = relationship(back_populates="order", cascade="all, delete-orphan",
                                                    order_by="OrderLine.id")

    @property
    def ship_to(self) -> dict:
        return json.loads(self.ship_to_json or "{}")


class OrderLine(Base):
    __tablename__ = "ebay_order_lines"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("ebay_orders.id", ondelete="CASCADE"), index=True)
    line_item_id: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    sku: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    legacy_item_id: Mapped[str | None] = mapped_column(String(30), nullable=True)
    ebay_line_status: Mapped[str | None] = mapped_column(String(30), nullable=True)

    status: Mapped[str] = mapped_column(String(20), default=LineStatus.NEW, index=True)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    eligible_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # snapshot of what was ordered (mapping may change later)
    ali_product_id: Mapped[str | None] = mapped_column(String(30), nullable=True)
    ali_sku_attr: Mapped[str | None] = mapped_column(String(300), nullable=True)
    ali_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ali_order_id: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    ali_order_status: Mapped[str | None] = mapped_column(String(50), nullable=True)
    placed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    placed_by: Mapped[str | None] = mapped_column(String(20), nullable=True)  # auto|manual|marked|ebay-note

    tracking_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    tracking_carrier: Mapped[str | None] = mapped_column(String(50), nullable=True)
    tracking_source: Mapped[str | None] = mapped_column(String(20), nullable=True)  # aliexpress | manual
    tracking_uploaded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ebay_fulfillment_id: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # eBay My eBay note on this line: None | "pending" ("Ordering…" written) | "done" ("Ordered…" written)
    ebay_note_state: Mapped[str | None] = mapped_column(String(10), nullable=True)
    ebay_note_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    order: Mapped[EbayOrder] = relationship(back_populates="lines")
