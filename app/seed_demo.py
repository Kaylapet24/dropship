"""Demo mappings for MOCK_APIS=true (fake AliExpress ids ending in 0 are 'dead')."""
from sqlalchemy import func, select

from app.db import session_scope
from app.modules.aliexpress_map import service as amap
from app.modules.aliexpress_map.models import AliMapping


def seed() -> None:
    with session_scope() as db:
        if db.scalar(select(func.count()).select_from(AliMapping)):
            return
        amap.upsert_mapping(db, custom_sku="AENWD1001", link="https://www.aliexpress.com/item/1005001234561.html",
                            variant_label="Warm white")
        amap.upsert_mapping(db, custom_sku="AENWD1002", link="1005001234562", quantity_multiplier=1)
        amap.upsert_mapping(db, custom_sku="AENWD1003", link="https://www.aliexpress.us/item/1005001234560.html",
                            variant_label="Grey / 40x60cm")
        amap.upsert_mapping(db, custom_sku="AEWD2001", link="1005002200011", variant_label="Natural",
                            agent_price="4.00")
        amap.upsert_mapping(db, custom_sku="AEWD2002", link="1005002200023", agent_price="5.50")
        from app.config import settings
        if settings.mock_apis:  # demo agent for trying the agent pages
            from app.core.models import User
            from app.core.security import hash_password
            if not db.query(User).filter(User.username == "demo_agent").first():
                db.add(User(username="demo_agent", password_hash=hash_password("demo-agent-pass"), role="agent"))
