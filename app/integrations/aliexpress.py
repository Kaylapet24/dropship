"""AliExpress Open Platform (IOP gateway) client for the Dropshipping APIs.

Business APIs are POSTed to {gateway}/sync with `method=<api name>`;
system APIs (OAuth tokens) to {gateway}/rest/<path>. Requests are signed with
HMAC-SHA256 over the sorted key+value pairs (system APIs prefix the path).

Error handling contract (relied on by the Orders module):
  * AliApiError  -> AliExpress answered and rejected the call. Nothing was created.
  * httpx errors -> transport problem; outcome unknown.
"""
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from urllib.parse import urlencode

import httpx

from app.config import settings


class AliApiError(Exception):
    def __init__(self, code: str, message: str, raw: dict | None = None):
        super().__init__(f"[{code}] {message}")
        self.code, self.message, self.raw = code, message, raw or {}


@dataclass
class ProductCheck:
    state: str               # active | inactive | error
    reason: str = ""
    title: str | None = None
    price: str | None = None
    stock: int | None = None


@dataclass
class AliOrderInfo:
    status: str | None
    tracking: list[tuple[str, str]]  # (tracking_number, logistics service / carrier)


def sign(secret: str, params: dict, api_path: str = "") -> str:
    base = api_path + "".join(f"{k}{params[k]}" for k in sorted(params))
    return hmac.new(secret.encode(), base.encode(), hashlib.sha256).hexdigest().upper()


def _unwrap(resp: dict) -> dict:
    for k, v in resp.items():
        if k.endswith("_response") and isinstance(v, dict):
            return v
    return resp


def _find(d, *names):
    """Depth-first search for the first key in `names` (API responses nest unpredictably)."""
    if isinstance(d, dict):
        for n in names:
            if n in d:
                return d[n]
        for v in d.values():
            r = _find(v, *names)
            if r is not None:
                return r
    elif isinstance(d, list):
        for v in d:
            r = _find(v, *names)
            if r is not None:
                return r
    return None


def _as_list(x) -> list:
    if x is None:
        return []
    if isinstance(x, list):
        return x
    if isinstance(x, dict) and len(x) == 1 and isinstance(next(iter(x.values())), list):
        return next(iter(x.values()))  # {"ae_item_sku_info_d_t_o": [...]} style wrappers
    return [x]


PRODUCT_GONE_HINTS = ("not exist", "not found", "offline", "off shelf", "delete", "invalid product",
                      "product_id", "item_not", "product not", "no longer")


class AliExpressClient:
    def __init__(self, token_provider: Callable[[], str | None]):
        self.http = httpx.Client(timeout=45)
        self.token_provider = token_provider

    # ---------- low level ----------
    def _base_params(self) -> dict:
        if not settings.ali_configured:
            raise AliApiError("NOT_CONFIGURED", "ALI_APP_KEY / ALI_APP_SECRET are not set")
        return {"app_key": settings.ali_app_key, "timestamp": str(int(time.time() * 1000)),
                "sign_method": "sha256"}

    @staticmethod
    def _check(resp: dict) -> dict:
        if "error_response" in resp:
            e = resp["error_response"]
            raise AliApiError(str(e.get("code")), f"{e.get('msg', '')} {e.get('sub_msg', '')}".strip(), resp)
        if str(resp.get("code", "0")) not in ("0", ""):
            raise AliApiError(str(resp.get("code")), resp.get("message") or resp.get("msg") or "error", resp)
        return resp

    def call(self, method: str, params: dict) -> dict:
        p = self._base_params() | {"method": method}
        token = self.token_provider()
        if not token:
            raise AliApiError("NO_TOKEN", "AliExpress is not authorized yet — use Connections → Authorize AliExpress")
        p["session"] = token
        for k, v in params.items():
            p[k] = json.dumps(v, separators=(",", ":")) if isinstance(v, (dict, list)) else str(v)
        p["sign"] = sign(settings.ali_app_secret, p)
        r = self.http.post(f"{settings.ali_gateway}/sync", data=p)
        r.raise_for_status()
        return self._check(r.json())

    def system_call(self, path: str, params: dict) -> dict:
        p = self._base_params() | {k: str(v) for k, v in params.items()}
        p["sign"] = sign(settings.ali_app_secret, p, path)
        r = self.http.post(f"{settings.ali_gateway}/rest{path}", data=p)
        r.raise_for_status()
        return self._check(r.json())

    # ---------- OAuth ----------
    @staticmethod
    def authorize_url(redirect_uri: str) -> str:
        q = urlencode({"response_type": "code", "force_auth": "true", "redirect_uri": redirect_uri,
                       "client_id": settings.ali_app_key})
        return f"{settings.ali_gateway}/oauth/authorize?{q}"

    @staticmethod
    def parse_token_response(d: dict) -> dict:
        now = datetime.utcnow()

        def when(rel_key, abs_key):
            if d.get(rel_key):
                return now + timedelta(seconds=int(d[rel_key]))
            if d.get(abs_key):
                v = int(d[abs_key])
                return datetime.utcfromtimestamp(v / 1000 if v > 10**12 else v)
            return None
        return {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
                "access_expires_at": when("expires_in", "expire_time"),
                "refresh_expires_at": when("refresh_expires_in", "refresh_token_valid_time"),
                "account": d.get("account") or d.get("user_nick")}

    def create_token(self, code: str) -> dict:
        return self.parse_token_response(self.system_call("/auth/token/create", {"code": code}))

    def refresh_token(self, refresh_token: str) -> dict:
        return self.parse_token_response(self.system_call("/auth/token/refresh", {"refresh_token": refresh_token}))

    # ---------- products ----------
    def get_product(self, product_id: str) -> dict:
        resp = self.call("aliexpress.ds.product.get", {
            "product_id": product_id, "ship_to_country": settings.ali_ship_to_country,
            "target_currency": settings.ali_currency, "target_language": settings.ali_language})
        return _unwrap(resp)

    def check_product(self, product_id: str, sku_attr: str | None) -> ProductCheck:
        try:
            data = self.get_product(product_id)
        except AliApiError as e:
            if e.code in ("NOT_CONFIGURED", "NO_TOKEN") or "token" in e.message.lower():
                return ProductCheck("error", str(e))
            msg = str(e).lower()
            if any(h in msg for h in PRODUCT_GONE_HINTS):
                return ProductCheck("inactive", f"AliExpress says: {e.message}")
            return ProductCheck("error", str(e))
        except httpx.HTTPError as e:
            return ProductCheck("error", f"network: {e}")

        result = data.get("result") if isinstance(data.get("result"), dict) else data
        base = _find(result, "ae_item_base_info_dto") or {}
        title = base.get("subject")
        status = base.get("product_status_type")
        if not base:
            return ProductCheck("inactive", "No product data returned (removed or not available to ship to "
                                f"{settings.ali_ship_to_country})")
        if status and status.lower() != "onselling":
            return ProductCheck("inactive", f"Product status is '{status}'", title)

        skus = _as_list(_find(result, "ae_item_sku_info_dtos"))
        if not skus:
            return ProductCheck("active", "", title)

        def stock(s):
            for k in ("sku_available_stock", "s_k_u_available_stock", "ipm_sku_stock"):
                if s.get(k) is not None:
                    return int(s[k])
            return None if s.get("sku_stock") is None else (1 if s.get("sku_stock") else 0)

        if sku_attr:
            match = [s for s in skus if (s.get("sku_attr") or "") == sku_attr or str(s.get("sku_id")) == sku_attr]
            if not match:
                return ProductCheck("inactive", f"Variant '{sku_attr}' no longer exists on the listing", title)
            s = match[0]
            st = stock(s)
            price = s.get("offer_sale_price") or s.get("sku_price")
            if st is not None and st <= 0:
                return ProductCheck("inactive", "Variant is out of stock", title, price, st)
            return ProductCheck("active", "", title, price, st)

        total = sum((stock(s) or 0) for s in skus)
        price = skus[0].get("offer_sale_price") or skus[0].get("sku_price")
        if all(stock(s) is not None for s in skus) and total <= 0:
            return ProductCheck("inactive", "All variants out of stock", title, price, 0)
        return ProductCheck("active", "", title, price, total)

    # ---------- orders ----------
    def place_order(self, *, product_id: str, sku_attr: str | None, quantity: int, address: dict,
                    shipping_method: str | None, memo: str = "") -> list[str]:
        item = {"product_id": int(product_id), "product_count": int(quantity),
                "sku_attr": sku_attr or "", "logistics_service_name": shipping_method or "",
                "order_memo": memo}
        req = {"logistics_address": address, "product_items": [{k: v for k, v in item.items() if v != ""}]}
        resp = _unwrap(self.call(settings.ali_place_order_method,
                                 {"param_place_order_request4_open_api_d_t_o": req}))
        result = resp.get("result", resp)
        if result.get("is_success") is False or result.get("success") is False:
            raise AliApiError(str(result.get("error_code")), str(result.get("error_msg") or result), resp)
        # order_list usually looks like {"number": [8123..., ...]}
        ids = [str(i) for i in _as_list(_find(result, "order_list", "order_ids")) if not isinstance(i, dict)]
        if not ids:
            raise AliApiError("NO_ORDER_ID", f"Order call returned no order id: {str(resp)[:300]}", resp)
        return ids

    def get_order(self, order_id: str) -> AliOrderInfo:
        resp = _unwrap(self.call("aliexpress.trade.ds.order.get", {"single_order_query": {"order_id": order_id}}))
        result = resp.get("result", resp)
        infos = _as_list(_find(result, "logistics_info_list"))
        tracking = [(str(i.get("logistics_no")), str(i.get("logistics_service") or ""))
                    for i in infos if isinstance(i, dict) and i.get("logistics_no")]
        return AliOrderInfo(status=result.get("order_status"), tracking=tracking)
