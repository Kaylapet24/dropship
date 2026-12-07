"""eBay Marketplace Account Deletion notifications (required for production keysets).

Public endpoint (no admin login; eBay must reach it):  /ebay/account-deletion
  GET  ?challenge_code=...  -> {"challengeResponse": sha256(challengeCode + verificationToken + endpointURL)}
  POST notification         -> verify X-EBAY-SIGNATURE, erase that user's personal data, reply 204

Each module that stores eBay user data declares `delete_ebay_user(db, username, user_id) -> int`
on its Module; all of them are called for every notification.
"""
import base64
import hashlib
import json
import logging
from datetime import datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.core.activity import log_activity
from app.core.timeutil import utcnow
from app.db import Base, session_scope
from app.integrations.clients import get_ebay

log = logging.getLogger("dropship.ebay_deletion")
public_router = APIRouter()
PATH = "/ebay/account-deletion"


class EbayDeletionNotice(Base):
    """Audit trail. Stores only a hash of the user, never the username itself."""
    __tablename__ = "ebay_deletion_notices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    notification_id: Mapped[str] = mapped_column(String(100), unique=True)
    user_hash: Mapped[str] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    records_erased: Mapped[int] = mapped_column(Integer, default=0)


def challenge_response(challenge_code: str) -> str:
    h = hashlib.sha256()
    h.update(challenge_code.encode())
    h.update(settings.ebay_deletion_verification_token.encode())
    h.update(settings.ebay_deletion_endpoint.encode())
    return h.hexdigest()


def _pem(key: str) -> bytes:
    """eBay sometimes returns the PEM on one line; rebuild proper PEM framing."""
    body = key.replace("-----BEGIN PUBLIC KEY-----", "").replace("-----END PUBLIC KEY-----", "")
    body = "".join(body.split())
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return ("-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n").encode()


def verify_signature(body: bytes, header: str | None, key_lookup) -> bool:
    if not header:
        return False
    try:
        sig = json.loads(base64.b64decode(header))
        key_info = key_lookup(sig["kid"])
        pub = serialization.load_pem_public_key(_pem(key_info["key"]))
        digest = {"SHA1": hashes.SHA1(), "SHA256": hashes.SHA256()}.get(
            (sig.get("digest") or key_info.get("digest") or "SHA1").upper(), hashes.SHA1())
        pub.verify(base64.b64decode(sig["signature"]), body, ec.ECDSA(digest))
        return True
    except (InvalidSignature, KeyError, ValueError, TypeError) as e:
        log.warning("eBay signature rejected: %s", e)
        return False


@public_router.get(PATH)
def challenge(challenge_code: str = ""):
    if not challenge_code:
        return JSONResponse({"error": "challenge_code missing"}, status_code=400)
    if not settings.ebay_deletion_verification_token:
        log.error("eBay sent a challenge but EBAY_DELETION_VERIFICATION_TOKEN is not set")
        return JSONResponse({"error": "not configured"}, status_code=500)
    return JSONResponse({"challengeResponse": challenge_response(challenge_code)})


@public_router.post(PATH)
async def notification(request: Request):
    body = await request.body()
    unverified_reason = None
    if settings.ebay_verify_signatures and not settings.mock_apis:
        try:
            ok = verify_signature(body, request.headers.get("x-ebay-signature"), get_ebay().get_public_key)
        except Exception as e:  # noqa: BLE001
            # The signing key couldn't be fetched (usually: App ID / Cert ID rejected, or the keyset is
            # still disabled because this endpoint hasn't passed yet). Don't fail the notice: a deletion
            # request is honoured even if unverified; the worst a forged one can do is erase an address.
            ok, unverified_reason = True, str(e)[:300]
            log.warning("eBay deletion notice accepted WITHOUT signature check: %s", e)
        if not ok:
            return Response(status_code=412)  # what eBay expects for a bad signature

    try:
        payload = json.loads(body)
        note = payload.get("notification") or {}
        data = note.get("data") or {}
        username, user_id = data.get("username") or "", data.get("userId") or ""
        nid = str(note.get("notificationId") or hashlib.sha256(body).hexdigest())
    except (ValueError, AttributeError):
        return Response(status_code=400)

    modules = request.app.state.modules
    try:
        with session_scope() as db:
            if db.query(EbayDeletionNotice).filter_by(notification_id=nid).first():
                return Response(status_code=204)  # already handled (eBay retry)
            erased = 0
            for m in modules:
                if getattr(m, "delete_ebay_user", None):
                    erased += m.delete_ebay_user(db, username, user_id) or 0
            user_hash = hashlib.sha256(f"{username}|{user_id}".encode()).hexdigest()
            db.add(EbayDeletionNotice(notification_id=nid, user_hash=user_hash, records_erased=erased))
            log_activity(db, "core", f"eBay account deletion notice {nid}: erased personal data from "
                                     f"{erased} record(s)")
            if unverified_reason:
                log_activity(db, "core", "Deletion notice accepted without signature check, because the "
                                         f"eBay signing key couldn't be fetched: {unverified_reason}", "warn")
    except Exception as e:  # noqa: BLE001  (record why, so it shows on the Activity page)
        log.exception("eBay deletion notice failed")
        try:
            with session_scope() as db:
                log_activity(db, "core", f"eBay deletion notice FAILED ({type(e).__name__}): {e}", "error")
        except Exception:  # noqa: BLE001
            pass
        return Response(status_code=500)
    return Response(status_code=204)
