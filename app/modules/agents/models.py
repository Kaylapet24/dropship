from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.models import User
from app.core.timeutil import utcnow
from app.db import Base
from app.modules.orders.models import OrderLine


class A:
    """Assignment lifecycle.

    reserved ─(AliExpress order #)─► ordered ─(tracking)─► submitted ─(admin or auto)─► approved
        │                                                     │  └─(admin: fix tracking)─► needs_fix ─► submitted
        ├─(12h passed)─► expired          (back to pool)
        └─(agent gives it back)─► released (back to pool)
    Admin can also return any open assignment to the pool (returned), and eBay cancellations end it (cancelled).
    """
    RESERVED, ORDERED, SUBMITTED, NEEDS_FIX, APPROVED = "reserved", "ordered", "submitted", "needs_fix", "approved"
    EXPIRED, RELEASED, RETURNED, CANCELLED = "expired", "released", "returned", "cancelled"
    OPEN = (RESERVED, ORDERED, SUBMITTED, NEEDS_FIX)
    LABELS = {
        RESERVED: ("Reserved", "b-warn"), ORDERED: ("Ordered — needs tracking", "b-info"),
        SUBMITTED: ("Waiting for approval", "b-info"), NEEDS_FIX: ("Needs fix", "b-bad"),
        APPROVED: ("Approved", "b-ok"), EXPIRED: ("Expired", ""), RELEASED: ("Released", ""),
        RETURNED: ("Returned to pool", ""), CANCELLED: ("Cancelled on eBay", ""),
    }


class AgentAssignment(Base):
    __tablename__ = "agent_assignments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("ebay_order_lines.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(15), default=A.RESERVED, index=True)

    # what the agent must buy (snapshot at reservation)
    product_url: Mapped[str] = mapped_column(Text, default="")
    variant: Mapped[str | None] = mapped_column(Text, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    price_cents: Mapped[int] = mapped_column(Integer, default=0)       # fixed pay for this order

    reserved_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    ali_order_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    ordered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    tracking_number: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    carrier: Mapped[str | None] = mapped_column(String(50), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fix_requests: Mapped[int] = mapped_column(Integer, default=0)

    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(50), nullable=True)   # admin name or "auto"
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)         # shown to the agent
    admin_alert: Mapped[str | None] = mapped_column(Text, nullable=True)         # e.g. eBay upload failed
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    line: Mapped[OrderLine] = relationship()
    agent: Mapped[User] = relationship()
