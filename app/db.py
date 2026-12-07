import os
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import BASE_DIR, settings


class Base(DeclarativeBase):
    pass


_db_url = settings.database_url.strip()
# Render/Heroku give "postgres://" or "postgresql://"; use the psycopg 3 driver.
for _prefix in ("postgres://", "postgresql://"):
    if _db_url.startswith(_prefix):
        _db_url = "postgresql+psycopg://" + _db_url[len(_prefix):]
_is_sqlite = _db_url.startswith("sqlite")
if _is_sqlite and ":memory:" not in _db_url:
    path = _db_url.split("///", 1)[-1]
    if not os.path.isabs(path):  # relative paths are relative to the project folder, not the start folder
        path = str((BASE_DIR / path).resolve())
        _db_url = f"sqlite:///{path}"
    os.makedirs(os.path.dirname(path), exist_ok=True)

engine = create_engine(
    _db_url,
    connect_args={"check_same_thread": False, "timeout": 30} if _is_sqlite else {},
    pool_pre_ping=True,
)

if _is_sqlite:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope():
    """Session for background jobs: commits on success, rolls back on error."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_db():
    """FastAPI dependency."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def add_missing_columns() -> list[str]:
    """Tiny auto-migration: add columns that exist in the models but not yet in the database
    (create_all only creates missing *tables*). New columns must be nullable or have a default."""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    added = []
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                coltype = col.type.compile(dialect=engine.dialect)
                default = ""
                if col.default is not None and getattr(col.default, "is_scalar", False):
                    v = col.default.arg
                    if isinstance(v, bool):
                        lit = ("TRUE" if v else "FALSE") if not _is_sqlite else str(int(v))
                    elif isinstance(v, str):
                        lit = "'" + v.replace("'", "''") + "'"
                    else:
                        lit = str(v)
                    default = f" DEFAULT {lit}"
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {coltype}{default}'))
                added.append(f"{table.name}.{col.name}")
    return added
