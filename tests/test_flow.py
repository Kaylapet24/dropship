from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app  # noqa: F401  (creates tables, registers settings)
from app.core.settings_store import set_setting
from app.db import session_scope
from app.integrations.addresses import to_ali_address
from app.integrations.aliexpress import sign
from app.integrations.clients import get_ali, get_ebay
from app.modules.aliexpress_map import service as amap
from app.modules.orders import service as orders
from app.modules.orders.models import LineStatus as S, OrderLine
from app.seed_demo import seed


def statuses(db):
    return {(ln.order.ebay_order_id, ln.sku): ln.status for ln in db.scalars(select(OrderLine))}


def test_helpers():
    assert amap.parse_product_id("https://www.aliexpress.us/item/3256805554614749.html?spm=a2g0o") == "3256805554614749"
    assert amap.parse_product_id("1005001234567") == "1005001234567"
    assert amap.parse_product_id("https://example.com/foo") is None
    assert orders.parse_sku(" aenwd123 ", r"AENWD\d+") == "AENWD123"
    assert orders.parse_sku("AENWD12X", r"AENWD\d+") is None
    addr, missing = to_ali_address({"full_name": "A B", "address1": "1 St", "city": "X", "state": "tx",
                                    "zip": "78701-1234", "country": "US", "phone": "+1 (512) 555-0100"})
    assert addr["province"] == "Texas" and addr["zip"] == "78701" and addr["mobile_no"] == "5125550100"
    assert not missing
    assert sign("s", {"b": "2", "a": "1"}) == sign("s", {"a": "1", "b": "2"})


def test_end_to_end_mock_flow():
    seed()
    with session_scope() as db:
        ali, ebay = get_ali(db), get_ebay()
        set_setting(db, "orders.fulfillment_mode", "manual")
        set_setting(db, "orders.recheck_before_place", True)
        # mappings start unchecked -> link check job runs
        amap.run_due_checks(db, ali, pause_s=0)
        assert amap.get_by_sku(db, "AENWD1003").status == "needs_remap"   # fake id ends in 0 = dead
        assert amap.get_by_sku(db, "AENWD1001").status == "active"

        result = orders.job_sync_and_fulfill(db, ebay, ali)
        assert "manual mode" in result
        st = statuses(db)
        assert st[("12-00001-00001", "AENWD1001")] == S.READY       # 9h old, active link
        assert st[("12-00001-00002", "AENWD1002")] == S.HOLDING     # 2h old (< 6h)
        assert st[("12-00001-00003", "AENWD1003")] == S.LINK_INACTIVE
        assert st[("12-00001-00003", "AENWD1001")] == S.READY
        assert st[("12-00001-00004", "AENWD7777")] == S.UNMAPPED
        assert st[("12-00001-00005", "OLD-SKU-5")] == S.INVALID_SKU
        assert not ali.placed  # manual mode: nothing ordered

        # remap the dead link, switch to auto
        amap.check_mapping(db, amap.upsert_mapping(db, custom_sku="AENWD1003", link="1005009999991"), ali)
        set_setting(db, "orders.fulfillment_mode", "auto")
        orders.job_sync_and_fulfill(db, ebay, ali)
        st = statuses(db)
        assert st[("12-00001-00003", "AENWD1003")] == S.PLACED
        assert st[("12-00001-00001", "AENWD1001")] == S.PLACED
        assert st[("12-00001-00002", "AENWD1002")] == S.HOLDING
        assert len(ali.placed) == 3
        assert ali.placed[0]["address"]["province"] == "Texas"

        # running again must NOT double-order
        orders.job_sync_and_fulfill(db, ebay, ali)
        assert len(ali.placed) == 3

        # tracking: fetched from AliExpress, uploaded manually
        orders.job_fetch_tracking(db, ali, ebay)
        line = db.scalar(select(OrderLine).where(OrderLine.line_item_id == "12-00001-00001-L1"))
        assert line.ali_order_id and line.tracking_number and line.status == S.PLACED
        orders.upload_tracking(db, line, ebay, line.tracking_number, line.tracking_carrier)
        assert line.status == S.SHIPPED and ebay.uploads[-1]["tracking"] == line.tracking_number


def test_web_pages_and_auth():
    with TestClient(app) as c:
        assert c.get("/").status_code == 401
        auth = ("admin", "pw")
        for path in ["/", "/orders", "/orders?status=ready", "/aliexpress-map", "/aliexpress-map/new?sku=AENWD5",
                     "/settings", "/connections", "/activity", "/aliexpress-map/export.csv",
                     "/orders/12-00001-00001"]:
            r = c.get(path, auth=auth)
            assert r.status_code == 200, (path, r.text[:500])
        r = c.post("/orders/mode", data={"mode": "manual"}, auth=auth, headers={"origin": "https://evil.example"})
        assert r.status_code == 403
        r = c.post("/orders/mode", data={"mode": "manual"}, auth=auth, follow_redirects=False)
        assert r.status_code == 303
        r = c.post("/aliexpress-map/save", auth=auth, follow_redirects=False,
                   data={"custom_sku": "AENWD4242", "link": "https://www.aliexpress.com/item/1005004242421.html"})
        assert r.status_code == 303 and "active" in r.headers["location"]


def test_health_is_public():
    with TestClient(app) as c:
        for path in ("/health", "/ping"):
            r = c.get(path)
            assert r.status_code == 200 and r.text == "ok"
            assert c.head(path).status_code == 200
        assert c.get("/").status_code == 401  # everything else still needs login
