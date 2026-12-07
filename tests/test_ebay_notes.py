"""The eBay-note double-order guard, including losing the whole database."""
import pytest
from sqlalchemy import delete, select

from app.main import app  # noqa: F401
from app.config import settings
from app.core.settings_store import set_setting
from app.db import session_scope
from app.integrations.aliexpress import AliApiError
from app.integrations.fakes import FakeAli, FakeEbay
from app.modules.aliexpress_map import service as amap
from app.modules.aliexpress_map.models import AliMapping
from app.modules.orders import service as orders
from app.modules.orders.models import EbayOrder, LineStatus as S, OrderLine
from app.seed_demo import seed

PENDING, DONE = "Ordering from Aliexpress with webapp", "Ordered with webapp"
L1 = ("1234567890", "12-00001-00001-L1")   # 9h old, AENWD1001 (orderable)


def wipe_orders():
    with session_scope() as db:
        db.execute(delete(OrderLine))
        db.execute(delete(EbayOrder))


@pytest.fixture
def env():
    wipe_orders()
    seed()
    ebay, ali = FakeEbay(), FakeAli()
    with session_scope() as db:
        set_setting(db, "orders.fulfillment_mode", "auto")
        set_setting(db, "orders.ebay_notes_enabled", True)
        amap.upsert_mapping(db, custom_sku="AENWD1003", link="1005009999993")  # make all mappings live
        amap.run_due_checks(db, ali, pause_s=0)
    orders._verify_note.__defaults__ = (3, 0)  # no sleeping in tests
    yield ebay, ali
    wipe_orders()
    with session_scope() as db:  # leave the demo mappings as other tests expect them
        db.execute(delete(AliMapping))
    seed()


def line(db, key):
    return db.scalar(select(OrderLine).where(OrderLine.line_item_id == key[1]))


def test_notes_written_in_order(env):
    ebay, ali = env
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
        ln = line(db, L1)
        assert ln.status == S.PLACED and ln.ebay_note_state == "done"
    writes = [t for (i, x, t) in ebay.note_writes if (i, x) == L1]
    assert writes[0] == PENDING                       # 1) before ordering
    assert writes[-1] == f"{DONE}: {ln.ali_order_id}"  # 2) after ordering, with the AliExpress order #


def test_database_lost_no_reorder(env):
    ebay, ali = env
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
    placed_before = len(ali.placed)
    ali_ids = {p["id"] for p in ali.placed}
    assert placed_before == 3

    # Render restart: the whole database is gone (orders AND mappings)
    wipe_orders()
    with session_scope() as db:
        db.execute(delete(AliMapping))
    seed()
    with session_scope() as db:
        amap.upsert_mapping(db, custom_sku="AENWD1003", link="1005009999993")
        amap.run_due_checks(db, ali, pause_s=0)
        result = orders.job_sync_and_fulfill(db, ebay, ali)
        assert "3 taken from eBay notes" in result
        assert len(ali.placed) == placed_before  # nothing ordered twice
        recovered = db.scalars(select(OrderLine).where(OrderLine.status == S.PLACED)).all()
        assert {ln.ali_order_id for ln in recovered} == ali_ids  # order numbers recovered from the notes


def test_pending_note_blocks_then_retry(env):
    ebay, ali = env
    ebay.notes[L1] = PENDING  # crashed mid-order earlier, database since lost
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
        ln = line(db, L1)
        assert ln.status == S.ERROR and "UNKNOWN" in ln.status_reason
        assert all(p["address"]["full_name"] != "Jane Buyer" for p in ali.placed)
        # you checked AliExpress: nothing was ordered -> Retry clears the note, next sync orders it
        orders.clear_pending_note(db, ln, ebay)
        ln.status = S.NEW
        orders.evaluate_line(db, ln)
        db.commit()
        orders.job_sync_and_fulfill(db, ebay, ali)
        assert line(db, L1).status == S.PLACED


def test_own_note_kept(env):
    ebay, ali = env
    ebay.notes[L1] = "gift wrap please"
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
        assert ebay.notes[L1] == f"{DONE}: {line(db, L1).ali_order_id} | gift wrap please"


def test_rejected_order_removes_note(env, monkeypatch):
    ebay, ali = env
    ebay.notes[L1] = "my note"

    def reject(**kw):
        raise AliApiError("B_DROPSHIPPER_DELIVERY_ADDRESS_VALIDATE_FAIL", "bad address")
    monkeypatch.setattr(ali, "place_order", reject)
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
        assert line(db, L1).status == S.ERROR
    assert ebay.notes[L1] == "my note"  # nothing ordered -> your note is back, retry is safe


def test_unknown_result_keeps_pending_note(env, monkeypatch):
    ebay, ali = env

    def timeout(**kw):
        raise TimeoutError("read timed out")
    monkeypatch.setattr(ali, "place_order", timeout)
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
        assert line(db, L1).status == S.ERROR
    assert ebay.notes[L1] == PENDING


def test_unreadable_note_means_no_order(env, monkeypatch):
    ebay, ali = env
    monkeypatch.setattr(ebay, "get_line_notes", lambda days: {})  # writes "succeed" but can't be seen
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
        assert line(db, L1).status == S.ERROR and "read back" in line(db, L1).status_reason
    assert not ali.placed


def test_notes_api_down_means_no_order(env, monkeypatch):
    ebay, ali = env

    def down(days):
        raise RuntimeError("eBay 503")
    monkeypatch.setattr(ebay, "get_line_notes", down)
    with session_scope() as db:
        result = orders.job_sync_and_fulfill(db, ebay, ali)
        assert "UNREADABLE" in result
    assert not ali.placed


def test_mark_ordered_then_tracking(env):
    ebay, ali = env
    key = ("1234567890", "12-00001-00004-L1")  # AENWD7777: not mapped, so not automated
    with session_scope() as db:
        orders.job_sync_and_fulfill(db, ebay, ali)
        ln = line(db, key)
        assert ln.status == S.UNMAPPED
        orders.mark_ordered(db, ln, ebay, "Temu 4471")
        assert ln.status == S.PLACED and ln.ebay_note_state == "done"
        assert ebay.notes[key] == f"{DONE}: Temu 4471"
        orders.upload_tracking(db, ln, ebay, "9400111202555842332669", "USPS")
        assert ln.status == S.SHIPPED and ebay.uploads[-1]["tracking"] == "9400111202555842332669"


def test_dry_run_never_writes_notes(monkeypatch):
    monkeypatch.setattr(settings, "mock_apis", False)
    monkeypatch.setattr(settings, "dry_run", True)
    with session_scope() as db:
        assert orders.notes_enabled(db) and not orders._writes_notes(db)


def test_auto_migration_adds_columns(tmp_path):
    import sqlalchemy as sa
    from app import db as dbmod
    eng = sa.create_engine(f"sqlite:///{tmp_path/'old.db'}")
    with eng.begin() as c:  # an "old" table without the new columns
        c.execute(sa.text('CREATE TABLE ebay_order_lines (id INTEGER PRIMARY KEY, line_item_id VARCHAR(50))'))
    old_engine = dbmod.engine
    dbmod.engine = eng
    try:
        added = dbmod.add_missing_columns()
    finally:
        dbmod.engine = old_engine
    assert "ebay_order_lines.ebay_note_state" in added
