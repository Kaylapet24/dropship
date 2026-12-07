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
