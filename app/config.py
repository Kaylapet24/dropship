"""Environment configuration (secrets & deployment settings).

Runtime-tunable behaviour (poll intervals, auto/manual mode, ...) lives in the
database instead, editable from the Settings page. See app/core/settings_store.py.
"""
import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Project folder (the one containing app/ and .env), wherever the server is started from.
BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    # core
    admin_username: str = "admin"
    admin_password: str = "change-me"
    # Signs login cookies. Set a long random value in production (Render can generate one).
    secret_key: str = ""
    # On Render, RENDER_EXTERNAL_URL (e.g. https://dropship.onrender.com) is used automatically.
    public_base_url: str = os.environ.get("RENDER_EXTERNAL_URL", "http://localhost:8000")
    database_url: str = f"sqlite:///{BASE_DIR / 'data' / 'dropship.db'}"
    timezone: str = "America/Chicago"
    enabled_modules: str = "orders,aliexpress_map,agents"
    dry_run: bool = True
    mock_apis: bool = False
    disable_scheduler: bool = False  # used by tests

    # eBay
    ebay_env: str = "production"
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    ebay_refresh_token: str = ""
    ebay_scopes: str = "https://api.ebay.com/oauth/api_scope/sell.fulfillment"
    ebay_runame: str = ""
    ebay_site_id: int = 0  # Trading API site: 0 = eBay US  # RuName for the "Connect eBay" sign-in (Connections page)
    # Marketplace Account Deletion notifications (required for production keysets)
    ebay_deletion_verification_token: str = ""   # 32-80 chars: letters, digits, _ and -
    ebay_deletion_endpoint_url: str = ""         # blank = PUBLIC_BASE_URL + /ebay/account-deletion
    ebay_verify_signatures: bool = True

    @property
    def ebay_deletion_endpoint(self) -> str:
        return self.ebay_deletion_endpoint_url or f"{self.public_base_url.rstrip('/')}/ebay/account-deletion"

    # AliExpress
    ali_app_key: str = ""
    ali_app_secret: str = ""
    ali_gateway: str = "https://api-sg.aliexpress.com"
    ali_ship_to_country: str = "US"
    ali_currency: str = "USD"
    ali_language: str = "en"
    ali_place_order_method: str = "aliexpress.trade.buy.placeorder"

    @property
    def module_list(self) -> list[str]:
        return [m.strip() for m in self.enabled_modules.split(",") if m.strip()]

    @property
    def ebay_configured(self) -> bool:
        # the refresh token can also come from "Connect eBay" (stored in the database)
        return bool(self.ebay_client_id and self.ebay_client_secret)

    @property
    def ebay_auth_host(self) -> str:
        return "https://auth.sandbox.ebay.com" if self.ebay_env == "sandbox" else "https://auth.ebay.com"

    @property
    def ebay_api_host(self) -> str:
        return "https://api.sandbox.ebay.com" if self.ebay_env == "sandbox" else "https://api.ebay.com"

    @property
    def ebay_callback_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}/connections/ebay/callback"

    @property
    def ali_configured(self) -> bool:
        return bool(self.ali_app_key and self.ali_app_secret)


settings = Settings()
