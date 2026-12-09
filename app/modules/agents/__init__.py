from pathlib import Path

from sqlalchemy import func, select

from app.core.module_base import DashboardCard, JobDef, Module, SettingDef
from app.db import session_scope
from app.integrations.clients import get_ebay
from app.modules.agents import models, service
from app.modules.agents.models import A
from app.modules.agents.routes import agent_router, router


def job_maintenance() -> str:
    with session_scope() as db:
        ebay = get_ebay()
        expired = service.expire_due(db, ebay)
        cancelled = service.check_cancellations(db, ebay)
        approved = service.retry_auto_approvals(db, ebay)
    return f"{expired} expired, {cancelled} cancellation alerts, {approved} auto-approved"


def dashboard(db) -> DashboardCard:
    c = dict(db.execute(select(models.AgentAssignment.status, func.count())
                        .group_by(models.AgentAssignment.status)).all())
    unpaid = db.scalar(select(func.coalesce(func.sum(models.AgentAssignment.price_cents), 0))
                       .where(models.AgentAssignment.status == A.APPROVED,
                              models.AgentAssignment.paid_at.is_(None))) or 0
    return DashboardCard("Agents", [
        ("In pool", len(service.pool(db)), "/agents/pool", "muted"),
        ("Reserved / ordered", c.get(A.RESERVED, 0) + c.get(A.ORDERED, 0) + c.get(A.NEEDS_FIX, 0), "/agents", "muted"),
        ("Waiting for approval", c.get(A.SUBMITTED, 0), "/agents", "warn" if c.get(A.SUBMITTED) else "ok"),
        ("Unpaid to agents", f"${unpaid / 100:,.2f}", "/agents/ledger", "warn" if unpaid else "muted"),
    ])


module = Module(
    slug="agents",
    name="Agents",
    url_prefix="/agents",
    description="AEWD orders ordered by hand by agents, reviewed by you, paid a fixed price per order.",
    router=router,
    agent_router=agent_router,
    agent_nav=[("Order pool", "/agents/pool"), ("My orders", "/agents/mine")],
    templates_dir=Path(__file__).parent / "templates",
    settings=[
        SettingDef("agents.max_holds", "Max orders an agent can hold at once", "int", 3, min=1,
                   help="Counts reservations without an AliExpress order number yet."),
        SettingDef("agents.reservation_hours", "Reservation time (hours)", "float", 12, min=0.5,
                   help="Time to enter the AliExpress order number before the order goes back to the pool."),
        SettingDef("agents.default_price", "Default price per order ($)", "float", 0.0, min=0,
                   help="What an agent earns per approved order, unless the mapping has its own agent price."),
        SettingDef("agents.job_minutes", "Check expiries & cancellations every (minutes)", "int", 5, min=1),
    ],
    jobs=[JobDef("agents.maintenance", "Agents: expire reservations, cancellations, auto-approve",
                 job_maintenance, interval_setting="agents.job_minutes")],
    dashboard=dashboard,
)
