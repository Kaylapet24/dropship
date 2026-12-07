"""Runs module jobs on intervals. One lock per job so a job never overlaps itself
(important: the order-placing job must never run twice at once)."""
import logging
import threading
from datetime import timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from app.core.module_base import JobDef
from app.core.settings_store import get_setting
from app.core.timeutil import utcnow
from app.db import session_scope

logger = logging.getLogger("dropship.jobs")


class JobManager:
    def __init__(self):
        self.sched = BackgroundScheduler(timezone="UTC")
        self.jobs: dict[str, JobDef] = {}
        self.locks: dict[str, threading.Lock] = {}
        self.state: dict[str, dict] = {}

    def register(self, job: JobDef) -> None:
        self.jobs[job.id] = job
        self.locks[job.id] = threading.Lock()
        self.state[job.id] = {"last_run": None, "last_result": None, "ok": None}

    def _interval(self, job: JobDef) -> int:
        if job.interval_setting:
            with session_scope() as db:
                return max(1, int(get_setting(db, job.interval_setting, job.interval_minutes)))
        return job.interval_minutes

    def start(self) -> None:
        for i, job in enumerate(self.jobs.values()):
            self.sched.add_job(
                self.run, "interval", minutes=self._interval(job), id=job.id, args=[job.id],
                max_instances=1, coalesce=True, misfire_grace_time=300,
                next_run_time=utcnow() + timedelta(seconds=20 + 10 * i),
            )
        self.sched.start()

    def shutdown(self) -> None:
        if self.sched.running:
            self.sched.shutdown(wait=False)

    def reschedule_all(self) -> None:
        if not self.sched.running:
            return
        for job in self.jobs.values():
            self.sched.reschedule_job(job.id, trigger="interval", minutes=self._interval(job))

    def run(self, job_id: str) -> str:
        lock = self.locks[job_id]
        if not lock.acquire(blocking=False):
            return "already running"
        try:
            with session_scope() as db:
                if not get_setting(db, "core.automation_enabled", True):
                    result, ok = "skipped: automation is paused", True
                    self.state[job_id].update(last_run=utcnow(), last_result=result, ok=ok)
                    return result
            result = self.jobs[job_id].func() or "done"
            ok = True
        except Exception as e:  # noqa: BLE001
            logger.exception("job %s failed", job_id)
            result, ok = f"error: {e}", False
        finally:
            lock.release()
        self.state[job_id].update(last_run=utcnow(), last_result=result, ok=ok)
        return result

    def run_in_background(self, job_id: str) -> None:
        threading.Thread(target=self.run, args=(job_id,), daemon=True).start()

    def status(self) -> list[dict]:
        out = []
        for job in self.jobs.values():
            next_run = None
            if self.sched.running and (j := self.sched.get_job(job.id)) and j.next_run_time:
                next_run = j.next_run_time.replace(tzinfo=None)
            out.append({"id": job.id, "name": job.name, "next_run": next_run,
                        "running": self.locks[job.id].locked(), **self.state[job.id]})
        return out
