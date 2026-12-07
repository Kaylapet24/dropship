from pathlib import Path

from sqlalchemy import func, select

from app.core.module_base import DashboardCard, JobDef, Module, SettingDef
from app.db import session_scope
from app.integrations.clients import get_ali
from app.modules.aliexpress_map import models, service
from app.modules.aliexpress_map.routes import router


def job_check_links() -> str:
    with session_scope() as db:
        c = service.run_due_checks(db, get_ali(db))
    return f"checked {sum(c.values())}: {c['active']} ok, {c['inactive']} need remap, {c['error']} errors"


def dashboard(db) -> DashboardCard:
    counts = dict(db.execute(select(models.AliMapping.status, func.count())
                             .group_by(models.AliMapping.status)).all())
    p = "/aliexpress-map"
    return DashboardCard("AliExpress Map", [
        ("Need remapping", counts.get(models.NEEDS_REMAP, 0), f"{p}?status=needs_remap",
         "bad" if counts.get(models.NEEDS_REMAP) else "ok"),
        ("Active links", counts.get(models.ACTIVE, 0), f"{p}?status=active", "ok"),
        ("Unchecked", counts.get(models.UNCHECKED, 0), f"{p}?status=unchecked", "muted"),
        ("Paused", counts.get(models.PAUSED, 0), f"{p}?status=paused", "muted"),
    ])


module = Module(
    slug="aliexpress_map",
    name="AliExpress Map",
    url_prefix="/aliexpress-map",
    description="Maps eBay Custom SKUs to AliExpress products and checks the links are still alive.",
    router=router,
    templates_dir=Path(__file__).parent / "templates",
    settings=[
        SettingDef("aliexpress_map.check_interval_days", "Re-check each link every N days", "float", 1,
                   min=0.1, help="1 = daily, 3 = every 3 days. Decimals allowed (0.5 = twice a day)."),
        SettingDef("aliexpress_map.job_minutes", "Look for due link checks every (minutes)", "int", 60, min=5),
        SettingDef("aliexpress_map.batch_size", "Max links checked per run", "int", 200, min=1),
        SettingDef("aliexpress_map.max_errors", "Flag for remap after N failed checks in a row", "int", 3, min=1,
                   help="API/network errors (not 'product gone' answers) are retried this many times first."),
    ],
    jobs=[JobDef("aliexpress_map.check_links", "Check AliExpress links", job_check_links,
                 interval_setting="aliexpress_map.job_minutes")],
    dashboard=dashboard,
)
