from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timeutil import utcnow
from app.db import Base

# Mapping statuses
UNCHECKED = "unchecked"      # new / just relinked; checked on next run (and immediately on save)
ACTIVE = "active"            # link verified live + in stock -> orders may be placed
NEEDS_REMAP = "needs_remap"  # link dead / out of stock -> you need to map a new link
PAUSED = "paused"            # you disabled it manually; orders won't be placed

STATUSES = [ACTIVE, NEEDS_REMAP, UNCHECKED, PAUSED]


class AliMapping(Base):
    __tablename__ = "ali_mappings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    custom_sku: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    product_id: Mapped[str] = mapped_column(String(30))
    product_url: Mapped[str] = mapped_column(Text, default="")
    sku_attr: Mapped[str | None] = mapped_column(String(300), nullable=True)   # variant, e.g. "14:193#Black;5:100014064"
    variant_label: Mapped[str | None] = mapped_column(String(200), nullable=True)  # human note, e.g. "Black / L"
    quantity_multiplier: Mapped[int] = mapped_column(Integer, default=1)        # eBay "2-pack" -> 2
    shipping_method: Mapped[str | None] = mapped_column(String(100), nullable=True)  # e.g. CAINIAO_STANDARD
    agent_price_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)  # AEWD: fixed pay per order
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_price: Mapped[str | None] = mapped_column(String(30), nullable=True)
    last_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=UNCHECKED, index=True)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_errors: Mapped[int] = mapped_column(Integer, default=0)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_active_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    flagged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    history: Mapped[list["AliMappingEvent"]] = relationship(
        back_populates="mapping", cascade="all, delete-orphan", order_by="AliMappingEvent.ts.desc()")


class AliMappingEvent(Base):
    __tablename__ = "ali_mapping_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mapping_id: Mapped[int] = mapped_column(ForeignKey("ali_mappings.id", ondelete="CASCADE"), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    event: Mapped[str] = mapped_column(String(30))   # created | relinked | flagged | restored | paused | resumed
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    mapping: Mapped[AliMapping] = relationship(back_populates="history")
