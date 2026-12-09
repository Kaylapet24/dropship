"""Fake eBay / AliExpress clients for MOCK_APIS=true and tests. No network."""
import itertools
from datetime import datetime, timedelta

from app.core.timeutil import utcnow
from app.integrations.aliexpress import AliOrderInfo, ProductCheck


def _ebay_order(oid, created: datetime, lines, name="Jane Buyer", paid=True):
    return {
        "orderId": oid,
        "creationDate": created.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "orderPaymentStatus": "PAID" if paid else "PENDING",
        "orderFulfillmentStatus": "NOT_STARTED",
        "cancelStatus": {"cancelState": "NONE_REQUESTED"},
        "buyer": {"username": name.lower().replace(" ", "_")},
        "pricingSummary": {"total": {"value": "24.99", "currency": "USD"}},
        "fulfillmentStartInstructions": [{"shippingStep": {"shipTo": {
            "fullName": name,
            "contactAddress": {"addressLine1": "123 Main St", "city": "Austin", "stateOrProvince": "TX",
                               "postalCode": "78701-1234", "countryCode": "US"},
            "primaryPhone": {"phoneNumber": "+1 512 555 0100"}}}}],
        "lineItems": [{"lineItemId": f"{oid}-L{i}", "sku": sku, "title": title, "quantity": qty,
                       "legacyItemId": "1234567890", "lineItemFulfillmentStatus": "NOT_STARTED"}
                      for i, (sku, title, qty) in enumerate(lines, 1)],
    }


class FakeEbay:
    def __init__(self):
        now = utcnow()
        self.uploads: list[dict] = []
        self.notes: dict[tuple[str, str], str] = {}
        self.note_writes: list[tuple] = []
        self.orders = [
            _ebay_order("12-00001-00001", now - timedelta(hours=9), [("AENWD1001", "LED Desk Lamp", 1)]),
            _ebay_order("12-00001-00002", now - timedelta(hours=2), [("AENWD1002", "Phone Stand", 2)],
                        "Sam Smith"),
            _ebay_order("12-00001-00003", now - timedelta(hours=12),
                        [("AENWD1003", "Silicone Mat", 1), ("AENWD1001", "LED Desk Lamp", 1)], "Lee Park"),
            _ebay_order("12-00001-00004", now - timedelta(hours=7), [("AENWD7777", "Cable Organizer", 1)],
                        "Ana Diaz"),
            _ebay_order("12-00001-00005", now - timedelta(hours=8), [("OLD-SKU-5", "Legacy listing", 1)],
                        "Kim Lee"),
            # AEWD = ordered by hand by agents
            _ebay_order("12-00001-00006", now - timedelta(hours=10), [("AEWD2001", "Bamboo Bath Caddy", 1)],
                        "Rosa Vega"),
            _ebay_order("12-00001-00007", now - timedelta(hours=11), [("AEWD2002", "Magnetic Knife Strip", 2)],
                        "Tom Reed"),
            _ebay_order("12-00001-00008", now - timedelta(hours=1), [("AEWD2001", "Bamboo Bath Caddy", 1)],
                        "Uma Shah"),
        ]

    def iter_orders(self, since):
        yield from self.orders

    def set_line_note(self, item_id, transaction_id, text):
        self.note_writes.append((item_id, transaction_id, text))
        if text:
            self.notes[(item_id, transaction_id)] = text[:255]
        else:
            self.notes.pop((item_id, transaction_id), None)

    def get_line_notes(self, days):
        return dict(self.notes)

    def upload_tracking(self, order_id, line_items, tracking_number, carrier_code, shipped_at):
        self.uploads.append({"order_id": order_id, "lines": line_items, "tracking": tracking_number,
                             "carrier": carrier_code})
        return f"FAKE-FUL-{len(self.uploads)}"


class FakeAli:
    """Product ids ending in 0 are 'dead' links; everything else is in stock."""
    _ids = itertools.count(8100000000001)

    def __init__(self):
        self.placed: list[dict] = []

    def check_product(self, product_id, sku_attr):
        if str(product_id).endswith("0"):
            return ProductCheck("inactive", "Product status is 'offline' (mock)")
        return ProductCheck("active", "", f"Mock product {product_id}", "5.49", 120)

    def place_order(self, *, product_id, sku_attr, quantity, address, shipping_method, memo=""):
        oid = str(next(self._ids))
        self.placed.append({"product_id": product_id, "qty": quantity, "address": address, "id": oid})
        return [oid]

    def get_order(self, order_id):
        return AliOrderInfo("WAIT_BUYER_ACCEPT_GOODS", [(f"LP00{order_id[-8:]}", "CAINIAO_STANDARD")])

    @staticmethod
    def authorize_url(redirect_uri):
        return redirect_uri + "?code=mock"
