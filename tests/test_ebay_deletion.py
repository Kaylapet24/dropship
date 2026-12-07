import base64
import hashlib
import json

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import settings
from app.core import ebay_compliance as ec_mod
from app.db import session_scope
from app.main import app
from app.modules.orders import service as orders
from app.modules.orders.models import EbayOrder



def test_challenge_response(monkeypatch):
    monkeypatch.setattr(settings, "ebay_deletion_verification_token", "t" * 40)
    monkeypatch.setattr(settings, "public_base_url", "https://shop.example.com")
    with TestClient(app) as c:
        r = c.get("/ebay/account-deletion?challenge_code=abc123")  # no login needed
    expected = hashlib.sha256(("abc123" + "t" * 40 + "https://shop.example.com/ebay/account-deletion").encode()).hexdigest()
    assert r.status_code == 200 and r.json() == {"challengeResponse": expected}


def test_signature_verification():
    priv = ec.generate_private_key(ec.SECP256R1())
    pem = priv.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    one_line = pem.replace("\n", "")  # eBay sometimes sends it like this
    body = b'{"notification":{"data":{"username":"x"}}}'
    sig = base64.b64encode(priv.sign(body, ec.ECDSA(hashes.SHA1()))).decode()
    header = base64.b64encode(json.dumps({"alg": "ecdsa", "kid": "k1", "signature": sig,
                                          "digest": "SHA1"}).encode()).decode()
    lookup = lambda kid: {"key": one_line, "digest": "SHA1"}  # noqa: E731
    assert ec_mod.verify_signature(body, header, lookup)
    assert not ec_mod.verify_signature(body + b" ", header, lookup)
    assert not ec_mod.verify_signature(body, None, lookup)


def test_deletion_erases_buyer_data():
    from app.integrations.fakes import _ebay_order
    from app.core.timeutil import utcnow
    raw = _ebay_order("99-DEL-1", utcnow(), [("AENWD1001", "Lamp", 1)], name="Del Person")
    with session_scope() as db:
        orders.upsert_order(db, raw)
    note = {"metadata": {"topic": "MARKETPLACE_ACCOUNT_DELETION"},
            "notification": {"notificationId": "n-1", "data": {"username": "del_person", "userId": "u1"}}}
    with TestClient(app) as c:  # mock mode skips signature check
        assert c.post("/ebay/account-deletion", json=note).status_code == 204
        assert c.post("/ebay/account-deletion", json=note).status_code == 204  # retry is idempotent
    with session_scope() as db:
        o = db.scalar(select(EbayOrder).where(EbayOrder.ebay_order_id == "99-DEL-1"))
        assert o.buyer_username == orders.REDACTED
        assert "Del Person" not in o.ship_to_json + o.raw_json
        orders.upsert_order(db, raw)  # a later eBay sync must not bring the data back
        assert "Del Person" not in o.ship_to_json + o.raw_json
        assert db.scalar(select(ec_mod.EbayDeletionNotice).where(
            ec_mod.EbayDeletionNotice.notification_id == "n-1")).records_erased == 1
