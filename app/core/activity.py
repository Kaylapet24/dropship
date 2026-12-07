import logging

from sqlalchemy.orm import Session

from app.core.models import ActivityLog

logger = logging.getLogger("dropship")


def log_activity(db: Session, module: str, message: str, level: str = "info", ref: str | None = None) -> None:
    """Write to the activity feed (shown in the UI) and to the process log.

    Uses the caller's session so it commits together with the work it describes.
    """
    logger.log(logging.WARNING if level in ("warn", "error") else logging.INFO, "[%s] %s", module, message)
    db.add(ActivityLog(module=module, level=level, message=message[:2000], ref=ref))
