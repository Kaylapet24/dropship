"""Public health check for uptime pingers and Render's health check. No login, no database."""
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

health_router = APIRouter()


@health_router.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
@health_router.api_route("/ping", methods=["GET", "HEAD"], include_in_schema=False)
def health() -> PlainTextResponse:
    return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})
