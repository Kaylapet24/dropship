import httpx
from fastapi.testclient import TestClient

from app.config import settings
from app.core import routes
from app.core.models import OAuthToken
from app.db import session_scope
from app.integrations.ebay_keys import format_problems
from app.main import app

APP = "Jane-Dropship-PRD-a1b2c3d4e-5f6a7b8c"
CERT = "PRD-a1b2c3d4e5f6-7a8b-9c0d-1e2f-3a4b"
DEV = "1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d"


def test_key_diagnosis():
    assert format_problems(APP, CERT, "production") == []
    assert any("Dev ID" in p for p in format_problems(APP, DEV, "production"))
    assert any("swapped" in p for p in format_problems(CERT, APP, "production"))
    assert any("Sandbox" in p for p in format_problems(APP.replace("PRD", "SBX"), CERT.replace("PRD", "SBX"),
                                                       "production"))
    assert any("quotes" in p for p in format_problems(f'"{APP}"', CERT, "production"))


def test_connect_ebay_saves_token(monkeypatch):
    from app.integrations import clients
    monkeypatch.setattr(clients, "_ebay", None)  # restored after the test
    monkeypatch.setattr(settings, "mock_apis", False)
    monkeypatch.setattr(settings, "ebay_client_id", APP)
    monkeypatch.setattr(settings, "ebay_client_secret", CERT)
    monkeypatch.setattr(settings, "ebay_runame", "Jane-Jane-Dropship-abcdef")
    monkeypatch.setattr(routes, "check_keys", lambda *a: [])

    def fake_post(url, **kw):
        assert kw["data"]["grant_type"] == "authorization_code" and kw["data"]["code"] == "v^1.1#abc"
        return httpx.Response(200, json={"access_token": "AT", "refresh_token": "RT-123", "expires_in": 7200,
                                         "refresh_token_expires_in": 47304000})
    monkeypatch.setattr(routes.httpx, "post", fake_post)
    with TestClient(app) as c:
        r = c.get("/connections/ebay/authorize", auth=("admin", "pw"), follow_redirects=False)
        loc = r.headers["location"]
        assert loc.startswith("https://auth.ebay.com/oauth2/authorize") and "redirect_uri=Jane-Jane" in loc
        state = httpx.URL(loc).params["state"]
        r = c.get("/connections/ebay/callback", params={"code": "v^1.1#abc", "state": state,
                                                         "expires_in": "299"}, auth=("admin", "pw"),
                  follow_redirects=False)
        assert "eBay+connected" in r.headers["location"], r.headers["location"]
        # a replayed callback is refused
        r = c.get("/connections/ebay/callback", params={"code": "x", "state": state}, auth=("admin", "pw"),
                  follow_redirects=False)
        assert "err=" in r.headers["location"]
        assert c.get("/connections", auth=("admin", "pw")).status_code == 200
    with session_scope() as db:
        assert db.get(OAuthToken, "ebay").refresh_token == "RT-123"


def test_deletion_notice_ok_when_signing_key_unavailable(monkeypatch):
    """Keys rejected / keyset disabled -> notice is still accepted (no 500)."""
    import json
    from app.integrations import clients

    class BrokenEbay:
        def get_public_key(self, kid):
            raise RuntimeError("eBay app token failed (401): invalid_client")

    monkeypatch.setattr(settings, "mock_apis", False)
    monkeypatch.setattr(settings, "ebay_verify_signatures", True)
    monkeypatch.setattr(clients, "_ebay", BrokenEbay())
    import app.core.ebay_compliance as comp
    monkeypatch.setattr(comp, "get_ebay", lambda: BrokenEbay())
    body = json.dumps({"metadata": {"topic": "MARKETPLACE_ACCOUNT_DELETION"},
                       "notification": {"notificationId": "test-nid-1", "data": {
                           "username": "test_user", "userId": "ma8vp1jySJC", "eiasToken": "x"}}})
    import base64
    sig = base64.b64encode(json.dumps({"alg": "ECDSA", "kid": "k1", "signature": "AA==",
                                       "digest": "SHA1"}).encode()).decode()
    with TestClient(app) as c:
        r = c.post("/ebay/account-deletion", content=body, headers={"x-ebay-signature": sig,
                                                                     "content-type": "application/json"})
        assert r.status_code == 204, r.text
        r = c.post("/ebay/account-deletion", content=body, headers={"x-ebay-signature": sig})
        assert r.status_code == 204  # duplicate is fine
