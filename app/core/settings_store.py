"""Runtime settings stored in the DB as JSON, with defaults declared by modules."""
import json
from typing import Any

from sqlalchemy.orm import Session

from app.core.models import Setting
from app.core.module_base import SettingDef

_DEFS: dict[str, SettingDef] = {}

CORE_SETTINGS = [
    SettingDef("core.automation_enabled", "Automation enabled (master switch)", "bool", True,
               help="Turn off to pause all scheduled jobs immediately."),
]


def register(defs: list[SettingDef]) -> None:
    for d in defs:
        _DEFS[d.key] = d


def definition(key: str) -> SettingDef | None:
    return _DEFS.get(key)


def get_setting(db: Session, key: str, default: Any = None) -> Any:
    row = db.get(Setting, key)
    if row is not None:
        return json.loads(row.value)
    if key in _DEFS:
        return _DEFS[key].default
    return default


def set_setting(db: Session, key: str, value: Any) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=json.dumps(value)))
    else:
        row.value = json.dumps(value)
    db.flush()


register(CORE_SETTINGS)
