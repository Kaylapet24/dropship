from pathlib import Path

from sqlalchemy import func, select

from app.core.module_base import DashboardCard, JobDef, Module, SettingDef
from app.db import session_scope
from app.integrations.clients import get_ali, get_ebay
from app.modules.orders import models, service
from app.modules.orders.models import LineStatus as S
from app.modules.orders.routes import router


def job_sync() -> str:
    with session_scope() as db:
        return service.job_sync_and_fulfill(db, get_ebay(), get_ali(db))


def job_tracking() -> str:
    with session_scope() as db:
        return service.job_fetch_tracking(db, get_ali(db), get_ebay())


def dashboard(db) -> DashboardCard:
    c = dict(db.execute(select(models.OrderLine.status, func.count()).group_by(models.OrderLine.status)).all())
    from app.core.settings_store import get_setting
    mode = get_setting(db, "orders.fulfillment_mode")
    needs = c.get(S.UNMAPPED, 0) + c.get(S.LINK_INACTIVE, 0) + c.get(S.INVALID_SKU, 0) + c.get(S.ERROR, 0)
    return DashboardCard(f"Orders · {mode.upper()} mode", [
        ("Ready to order", c.get(S.READY, 0), "/orders?status=ready", "warn" if c.get(S.READY) else "muted"),
        ("Holding", c.get(S.HOLDING, 0), "/orders?status=holding", "muted"),
        ("Need attention", needs, "/orders?status=error" if c.get(S.ERROR) else "/orders?status=unmapped",
         "bad" if needs else "ok"),
        ("Awaiting tracking", c.get(S.PLACED, 0), "/orders?status=placed", "warn" if c.get(S.PLACED) else "muted"),
        ("Shipped", c.get(S.SHIPPED, 0), "/orders?status=shipped", "ok"),
    ])


module = Module(
    slug="orders",
    name="Orders",
    url_prefix="/orders",
    description="Pulls eBay orders, maps AENWD SKUs to AliExpress, and fulfils them.",
    router=router,
    templates_dir=Path(__file__).parent / "templates",
    settings=[
        SettingDef("orders.fulfillment_mode", "Fulfillment mode", "choice", "manual", ["manual", "auto"],
                   help="auto: eligible lines are ordered on AliExpress by the sync job. "
                        "manual: they wait in 'Ready to order' for you to click."),
        SettingDef("orders.poll_minutes", "Pull eBay orders every (minutes)", "int", 15, min=2),
        SettingDef("orders.hold_hours", "Wait this many hours after purchase before ordering", "float", 6, min=0,
                   help="Gives buyers time to cancel or change their address."),
        SettingDef("orders.lookback_days", "Look back this many days on each eBay pull", "float", 3, min=0.1),
        SettingDef("orders.sku_pattern", "Custom SKU pattern (regex)", "str", r"AENWD\d+",
                   help="Only lines whose Custom SKU fully matches are dropshipped."),
        SettingDef("orders.ebay_notes_enabled", "Use eBay notes to prevent double orders", "bool", True,
                   help="Before ordering, the eBay note on the sold item is checked; while ordering it says "
                        "the 'ordering' text, afterwards the 'ordered' text. Survives losing this server's "
                        "database. In DRY_RUN notes are only read, never written."),
        SettingDef("orders.note_pending_text", "eBay note while ordering", "str",
                   "Ordering from Aliexpress with webapp"),
        SettingDef("orders.note_done_text", "eBay note once ordered", "str", "Ordered with webapp",
                   help="The AliExpress order # is added after a colon. Lines whose note starts with either "
                        "text are never ordered again."),
        SettingDef("orders.agent_sku_pattern", "Agent Custom SKU pattern (regex)", "str", r"AEWD\d+",
                   help="Lines matching this go to the Agents pool (ordered by hand), never to the AliExpress API. "
                        "Needs the Agents module."),
        SettingDef("orders.recheck_before_place", "Re-check the AliExpress link right before ordering", "bool", True),
        SettingDef("orders.default_shipping_method", "Default AliExpress shipping method", "str", "",
                   help="e.g. CAINIAO_STANDARD. Blank lets AliExpress choose. A mapping's own method wins."),
        SettingDef("orders.ali_order_memo", "Note to AliExpress seller", "str",
                   "Dropshipping order: please do not include invoices, prices or promotional material."),
        SettingDef("orders.fallback_phone", "Fallback phone (if buyer has none)", "str", "",
                   help="AliExpress requires a phone number."),
        SettingDef("orders.tracking_minutes", "Fetch AliExpress tracking every (minutes)", "int", 360, min=15),
        SettingDef("orders.auto_upload_tracking", "Automatically upload fetched tracking to eBay", "bool", False,
                   help="Off = tracking is fetched and shown, you upload it manually."),
        SettingDef("orders.default_carrier", "Default eBay carrier code", "str", "Other",
                   help="Used when the carrier can't be guessed (e.g. USPS, UPS, FedEx, Cainiao, YunExpress)."),
    ],
    jobs=[
        JobDef("orders.sync_and_fulfill", "Pull eBay orders & fulfil", job_sync, interval_setting="orders.poll_minutes"),
        JobDef("orders.fetch_tracking", "Fetch AliExpress tracking", job_tracking,
               interval_setting="orders.tracking_minutes"),
    ],
    dashboard=dashboard,
    delete_ebay_user=service.delete_ebay_user,
)
