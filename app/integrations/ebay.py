"""eBay Sell Fulfillment API client.

Docs: https://developer.ebay.com/api-docs/sell/fulfillment/overview.html
Auth: OAuth user token minted from a long-lived refresh token.
"""
import threading
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
from datetime import datetime
from typing import Iterator

import httpx

from app.config import settings


class EbayError(Exception):
    pass


TRADING_NS = "{urn:ebay:apis:eBLBaseComponents}"
BASE_SCOPE = "https://api.ebay.com/oauth/api_scope"


def user_scopes() -> str:
    """Scopes for the user token: configured ones + the base scope (needed by the Trading API notes calls)."""
    scopes = settings.ebay_scopes.split()
    return " ".join(([BASE_SCOPE] if BASE_SCOPE not in scopes else []) + scopes)


def stored_refresh_token() -> str | None:
    """Refresh token saved by Connections -> Connect eBay (wins over EBAY_REFRESH_TOKEN in .env)."""
    from app.core.models import OAuthToken
    from app.db import session_scope
    with session_scope() as db:
        tok = db.get(OAuthToken, "ebay")
        return tok.refresh_token if tok else None


class EbayClient:
    def __init__(self):
        self.api = "https://api.sandbox.ebay.com" if settings.ebay_env == "sandbox" else "https://api.ebay.com"
        self.http = httpx.Client(timeout=30)
        self._token: str | None = None
        self._exp = 0.0
        self._lock = threading.Lock()

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._exp - 120:
                return self._token
            refresh = stored_refresh_token() or settings.ebay_refresh_token
            if not (settings.ebay_configured and refresh):
                raise EbayError("eBay is not connected: set EBAY_CLIENT_ID / EBAY_CLIENT_SECRET, "
                                "then use Connections -> Connect eBay")
            r = self.http.post(
                f"{self.api}/identity/v1/oauth2/token",
                auth=(settings.ebay_client_id, settings.ebay_client_secret),
                data={"grant_type": "refresh_token", "refresh_token": refresh,
                      "scope": user_scopes()},
            )
            if r.status_code != 200:
                raise EbayError(f"eBay token refresh failed ({r.status_code}): {r.text[:300]}")
            data = r.json()
            self._token, self._exp = data["access_token"], time.time() + int(data.get("expires_in", 7200))
            return self._token

    def forget_token(self) -> None:
        """Drop the cached access token (after a new refresh token is saved)."""
        with self._lock:
            self._token, self._exp = None, 0.0

    def _app_token(self) -> str:
        """Application (client-credentials) token: used for the Notification API public keys."""
        with self._lock:
            if getattr(self, "_app_tok", None) and time.time() < self._app_exp - 120:
                return self._app_tok
            if not (settings.ebay_client_id and settings.ebay_client_secret):
                raise EbayError("EBAY_CLIENT_ID / EBAY_CLIENT_SECRET are not set")
            r = self.http.post(f"{self.api}/identity/v1/oauth2/token",
                               auth=(settings.ebay_client_id, settings.ebay_client_secret),
                               data={"grant_type": "client_credentials",
                                     "scope": "https://api.ebay.com/oauth/api_scope"})
            if r.status_code != 200:
                raise EbayError(f"eBay app token failed ({r.status_code}): {r.text[:300]}")
            d = r.json()
            self._app_tok, self._app_exp = d["access_token"], time.time() + int(d.get("expires_in", 7200))
            return self._app_tok

    def get_public_key(self, kid: str) -> dict:
        """Notification API getPublicKey -> {"key": PEM, "algorithm": "ECDSA", "digest": "SHA1"} (cached)."""
        cache = self.__dict__.setdefault("_pubkeys", {})
        if kid not in cache:
            r = self.http.get(f"{self.api}/commerce/notification/v1/public_key/{kid}",
                              headers={"Authorization": f"Bearer {self._app_token()}"})
            if r.status_code != 200:
                raise EbayError(f"getPublicKey failed ({r.status_code}): {r.text[:300]}")
            cache[kid] = r.json()
        return cache[kid]

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json",
                   "Content-Type": "application/json"}
        r = self.http.request(method, f"{self.api}{path}", headers=headers, **kw)
        if r.status_code >= 400:
            raise EbayError(f"eBay {method} {path} -> {r.status_code}: {r.text[:500]}")
        return r

    def iter_orders(self, since: datetime) -> Iterator[dict]:
        """All orders created since `since` (naive UTC)."""
        params = {"filter": f"creationdate:[{since.strftime('%Y-%m-%dT%H:%M:%S.000Z')}..]",
                  "limit": 100, "offset": 0}
        while True:
            data = self._req("GET", "/sell/fulfillment/v1/order", params=params).json()
            yield from data.get("orders", [])
            params["offset"] += params["limit"]
            if params["offset"] >= int(data.get("total", 0)):
                break

    def get_order(self, order_id: str) -> dict:
        return self._req("GET", f"/sell/fulfillment/v1/order/{order_id}").json()

    def upload_tracking(self, order_id: str, line_items: list[tuple[str, int]], tracking_number: str,
                        carrier_code: str, shipped_at: datetime) -> str:
        """Create a shipping fulfillment (marks the line(s) shipped with tracking). Returns fulfillment id."""
        body = {
            "lineItems": [{"lineItemId": lid, "quantity": qty} for lid, qty in line_items],
            "shippedDate": shipped_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "shippingCarrierCode": carrier_code,
            "trackingNumber": tracking_number,
        }
        r = self._req("POST", f"/sell/fulfillment/v1/order/{order_id}/shipping_fulfillment", json=body)
        return r.headers.get("Location", "").rstrip("/").rsplit("/", 1)[-1] or "created"

    # ---------------- Trading API: My eBay notes on order line items ----------------
    def _trading(self, call: str, inner_xml: str) -> ET.Element:
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                f'<{call}Request xmlns="urn:ebay:apis:eBLBaseComponents">{inner_xml}</{call}Request>')
        r = self.http.post(f"{self.api}/ws/api.dll", content=body.encode(), headers={
            "X-EBAY-API-IAF-TOKEN": self._access_token(),
            "X-EBAY-API-CALL-NAME": call,
            "X-EBAY-API-SITEID": str(settings.ebay_site_id),
            "X-EBAY-API-COMPATIBILITY-LEVEL": "1415",
            "Content-Type": "text/xml"})
        if r.status_code >= 400:
            raise EbayError(f"eBay {call} -> HTTP {r.status_code}: {r.text[:300]}")
        root = ET.fromstring(r.content)
        if (root.findtext(f"{TRADING_NS}Ack") or "") == "Failure":
            msgs = [e.findtext(f"{TRADING_NS}LongMessage") or e.findtext(f"{TRADING_NS}ShortMessage") or ""
                    for e in root.iter(f"{TRADING_NS}Errors")
                    if (e.findtext(f"{TRADING_NS}SeverityCode") or "Error") == "Error"]
            raise EbayError(f"eBay {call} failed: {'; '.join(msgs) or r.text[:300]}")
        return root

    def set_line_note(self, item_id: str, transaction_id: str, text: str | None) -> None:
        """Replace the My eBay note on one order line item (None deletes it). Max 255 chars."""
        if text:
            inner = (f"<Action>AddOrUpdate</Action><ItemID>{escape(item_id)}</ItemID>"
                     f"<TransactionID>{escape(transaction_id)}</TransactionID><NoteText>{escape(text[:255])}</NoteText>")
        else:
            inner = (f"<Action>Delete</Action><ItemID>{escape(item_id)}</ItemID>"
                     f"<TransactionID>{escape(transaction_id)}</TransactionID>")
        self._trading("SetUserNotes", inner)

    def get_line_notes(self, days: int) -> dict[tuple[str, str], str]:
        """Notes on everything sold in the last `days` (max 60): {(item_id, transaction_id): note}."""
        days = max(1, min(60, int(days)))
        notes: dict[tuple[str, str], str] = {}
        page, pages = 1, 1
        while page <= pages:
            root = self._trading("GetMyeBaySelling",
                                 "<SoldList><Include>true</Include><IncludeNotes>true</IncludeNotes>"
                                 f"<DurationInDays>{days}</DurationInDays><Pagination><EntriesPerPage>200"
                                 f"</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination></SoldList>")
            for t in root.iter(f"{TRADING_NS}Transaction"):
                item = t.find(f"{TRADING_NS}Item")
                txn = t.findtext(f"{TRADING_NS}TransactionID")
                item_id = item.findtext(f"{TRADING_NS}ItemID") if item is not None else None
                note = (item.findtext(f"{TRADING_NS}PrivateNotes") if item is not None else None) \
                    or t.findtext(f"{TRADING_NS}PrivateNotes") or ""
                if item_id and txn is not None:
                    notes[(item_id, txn)] = note
            total = root.find(f".//{TRADING_NS}SoldList/{TRADING_NS}PaginationResult/{TRADING_NS}TotalNumberOfPages")
            pages = int(total.text) if total is not None and (total.text or "").isdigit() else 1
            page += 1
        return notes
