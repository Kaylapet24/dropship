"""Single place modules get API clients from (real or mock)."""
from datetime import timedelta

from sqlalchemy.orm import Session

from app.config import settings
from app.core.models import OAuthToken
from app.core.timeutil import utcnow
from app.integrations.aliexpress import AliExpressClient
from app.integrations.ebay import EbayClient
from app.integrations.fakes import FakeAli, FakeEbay

_ebay = None
_fake_ali = None


def get_ebay():
    global _ebay
    if _ebay is None:
        _ebay = FakeEbay() if settings.mock_apis else EbayClient()
    return _ebay


def get_ali(db: Session):
    global _fake_ali
    if settings.mock_apis:
        if _fake_ali is None:
            _fake_ali = FakeAli()
        return _fake_ali

    client: AliExpressClient

    def token_provider() -> str | None:
        tok = db.get(OAuthToken, "aliexpress")
        if tok is None:
            return None
        if tok.access_expires_at and tok.access_expires_at < utcnow() + timedelta(days=1) and tok.refresh_token:
            data = client.refresh_token(tok.refresh_token)
            for k, v in data.items():
                if v is not None:
                    setattr(tok, k, v)
            db.flush()
        return tok.access_token

    client = AliExpressClient(token_provider)
    return client


def save_ali_token(db: Session, data: dict) -> None:
    tok = db.get(OAuthToken, "aliexpress")
    if tok is None:
        db.add(OAuthToken(provider="aliexpress", **data))
    else:
        for k, v in data.items():
            setattr(tok, k, v)
    db.flush()
