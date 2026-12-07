import secrets
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import settings

_basic = HTTPBasic()


def require_admin(request: Request, creds: HTTPBasicCredentials = Depends(_basic)) -> str:
    ok_user = secrets.compare_digest(creds.username.encode(), settings.admin_username.encode())
    ok_pass = secrets.compare_digest(creds.password.encode(), settings.admin_password.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized",
                            headers={"WWW-Authenticate": "Basic"})
    # Basic-auth credentials are sent automatically by browsers, so block
    # cross-site form posts (CSRF): POSTs must come from this site.
    if request.method == "POST":
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.url.netloc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-site request blocked")
    return creds.username
