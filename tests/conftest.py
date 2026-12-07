import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp()
os.environ.update({
    # set TEST_DATABASE_URL to run the suite against Postgres
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_tmp}/test.db",
    "MOCK_APIS": "true",
    "DRY_RUN": "true",
    "DISABLE_SCHEDULER": "true",
    "ADMIN_USERNAME": "admin",
    "ADMIN_PASSWORD": "pw",
})
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
