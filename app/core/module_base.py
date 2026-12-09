"""The contract every module implements.

A module is a package under app/modules/<slug>/ whose __init__.py exposes a
`module = Module(...)` object. To add a module: create the package, add its
slug to ENABLED_MODULES, restart. Its tables, routes, settings, scheduled jobs
and dashboard card are picked up automatically.
"""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter
from sqlalchemy.orm import Session


@dataclass
class SettingDef:
    key: str                      # "<module>.<name>"
    label: str
    type: str = "str"             # str | int | float | bool | choice
    default: Any = None
    choices: list[str] | None = None
    help: str = ""
    min: float | None = None

    def parse(self, raw: str | None) -> Any:
        if self.type == "bool":
            return raw in ("on", "true", "1", "yes")
        raw = (raw or "").strip()
        if self.type in ("int", "float"):
            val = int(raw) if self.type == "int" else float(raw)
            if self.min is not None and val < self.min:
                raise ValueError(f"{self.label} must be at least {self.min}")
            return val
        if self.type == "choice":
            if raw not in (self.choices or []):
                raise ValueError(f"{self.label}: invalid choice {raw!r}")
        return raw


@dataclass
class JobDef:
    id: str
    name: str
    func: Callable[[], str | None]          # returns a short result message
    interval_setting: str | None = None     # setting key holding interval (minutes)
    interval_minutes: int = 60              # used if interval_setting is None


@dataclass
class DashboardCard:
    title: str
    stats: list[tuple[str, Any, str | None, str]]  # (label, value, link, tone: ok|warn|bad|muted)


@dataclass
class Module:
    slug: str
    name: str
    url_prefix: str
    description: str = ""
    router: APIRouter | None = None            # admin-only pages, mounted at url_prefix
    agent_router: APIRouter | None = None      # pages any logged-in user (agents) may open, at url_prefix
    agent_nav: list[tuple[str, str]] = field(default_factory=list)  # (label, path) menu items for agents
    templates_dir: Path | None = None
    settings: list[SettingDef] = field(default_factory=list)
    jobs: list[JobDef] = field(default_factory=list)
    dashboard: Callable[[Session], DashboardCard] | None = None
    # Called on eBay Marketplace Account Deletion: erase that user's personal data, return #records touched.
    # Every module that stores eBay buyer/user data must implement this.
    delete_ebay_user: Callable[[Session, str, str], int] | None = None
