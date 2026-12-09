import importlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.core import models as core_models  # noqa: F401  (register tables)
from app.core import settings_store
from app.core.module_base import Module
from app.core.ebay_compliance import public_router as ebay_public_router
from app.core.health import health_router
from app.core.routes import router as core_router
from app.core.scheduler import JobManager
from app.core.login import account_router, public_router as login_router
from app.core.security import LoginRequired, NotAllowed, require_admin, require_user
from app.core.web import build_templates
from app.db import Base, add_missing_columns, engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dropship")


def load_modules(names: list[str]) -> list[Module]:
    mods = []
    for name in names:
        mod = importlib.import_module(f"app.modules.{name}").module
        assert isinstance(mod, Module), f"app.modules.{name}.module must be a Module"
        mods.append(mod)
    return mods


def create_app() -> FastAPI:
    modules = load_modules(settings.module_list)
    Base.metadata.create_all(engine)  # importing modules registered their tables
    for col in add_missing_columns():
        log.info("Database upgraded: added column %s", col)
    for m in modules:
        settings_store.register(m.settings)

    jobs = JobManager()
    for m in modules:
        for j in m.jobs:
            jobs.register(j)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.mock_apis:
            from app.seed_demo import seed
            seed()
        if not settings.disable_scheduler:
            jobs.start()
            log.info("Scheduler started with jobs: %s", ", ".join(jobs.jobs))
        from app.config import ENV_FILE
        log.info(".env file: %s (%s); admin user: %r", ENV_FILE,
                 "found" if ENV_FILE.exists() else "NOT FOUND - using defaults", settings.admin_username)
        if settings.admin_password.startswith("change-me"):
            log.warning("DEFAULT ADMIN PASSWORD IN USE — set ADMIN_PASSWORD in .env")
        yield
        jobs.shutdown()

    app = FastAPI(title="Dropship Control", lifespan=lifespan, docs_url=None, redoc_url=None)
    admin = [Depends(require_admin)]  # admin pages; agents only get their module pages
    app.state.modules = modules
    app.state.jobs = jobs
    app.state.templates = build_templates(modules)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.include_router(health_router)  # public: /health and /ping for uptime pingers
    app.include_router(ebay_public_router)  # public: eBay must reach it without a password
    app.include_router(login_router)        # public: /login
    app.include_router(account_router)      # any logged-in user: /account/password
    app.include_router(core_router, dependencies=admin)
    for m in modules:
        if m.agent_router:
            app.include_router(m.agent_router, prefix=m.url_prefix, dependencies=[Depends(require_user)])
        if m.router:
            app.include_router(m.router, prefix=m.url_prefix, dependencies=admin)
    agent_paths = [p for m in modules for _, p in m.agent_nav]
    app.state.agent_home = agent_paths[0] if agent_paths else "/account/password"
    app.state.templates.env.globals["agent_home"] = app.state.agent_home

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(nxt)}" if request.method == "GET" else "/login",
                                status_code=303)

    @app.exception_handler(NotAllowed)
    async def _not_allowed(request: Request, exc: NotAllowed):
        return RedirectResponse(app.state.agent_home, status_code=303)

    return app


app = create_app()
