"""Template rendering + redirect helpers shared by all modules."""
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, FileSystemLoader

from app.config import settings
from app.core.timeutil import fmt_local

CORE_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"


def build_templates(modules) -> Jinja2Templates:
    t = Jinja2Templates(directory=str(CORE_TEMPLATES))
    loaders = [FileSystemLoader(str(CORE_TEMPLATES))]
    loaders += [FileSystemLoader(str(m.templates_dir)) for m in modules if m.templates_dir]
    t.env.loader = ChoiceLoader(loaders)
    t.env.filters["local"] = fmt_local
    t.env.filters["money"] = lambda cents: "—" if cents is None else f"${cents / 100:,.2f}"
    t.env.filters["iso"] = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""
    t.env.globals["cfg"] = settings
    t.env.globals["nav_modules"] = modules
    return t


def render(request: Request, name: str, **ctx):
    return request.app.state.templates.TemplateResponse(request, name, ctx)


def redirect(url: str, msg: str | None = None, error: bool = False) -> RedirectResponse:
    if msg:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urlencode({'err' if error else 'msg': msg})}"
    return RedirectResponse(url, status_code=303)
