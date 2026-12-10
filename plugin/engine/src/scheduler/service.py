"""System-monitor service: loads due scheduled jobs and runs them serially.

Guarantees mutual exclusion: at most one job runs at a time. Jobs that become
due while another is running are parked in the :class:`RunQueue` waitlist and
started in order as soon as the running job finishes.

The service is launched by the `schedule service` CLI command.  With
``--exit-when-idle`` it drains every due job and exits (the daily 05:00
batch); without it, it stays a daemon.

Besides jobs stored in ``scheduled_jobs``, the service scans two plain-text
folders:

* ``prompts/single/`` — run once, then a ``.done`` sidecar stops repeats;
* ``prompts/watchdog/`` — run once per day (the sidecar stores the date).

Deleting a ``.txt`` file removes that job; no database change is needed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.scheduler import file_jobs
from src.scheduler.plan import ScheduledJob, ScheduleSpec
from src.scheduler.queue import RunQueue
from src.storage.manager import StorageManager
from src.utils.time import local_timezone, utcnow_iso

logger = logging.getLogger(__name__)

# A searcher factory is an async context manager returning an object with
# an async ``search(prompt, condition, category) -> list[Deal]`` method.
SearcherFactory = Callable[[], Any]


class SchedulerService:
    """Daemon that polls for due scheduled jobs and executes them serially."""

    def __init__(
        self,
        storage: StorageManager,
        make_searcher: SearcherFactory,
        queue: RunQueue | None = None,
        poll_interval: float = 30.0,
        release_after_job: bool = True,
        single_dir: Path = file_jobs.SINGLE_DIR,
        watchdog_dir: Path = file_jobs.WATCHDOG_DIR,
        job_timeout: float = 600.0,
    ) -> None:
        self.storage = storage
        self.make_searcher = make_searcher
        self.queue = queue or RunQueue()
        self.poll_interval = float(poll_interval)
        # Daily batch mode keeps the model resident across jobs and releases
        # it once at the end; daemon mode releases after every job.
        self.release_after_job = release_after_job
        self.single_dir = single_dir
        self.watchdog_dir = watchdog_dir
        # Hard cap per job so a hung browser/LLM call cannot stall the batch.
        self.job_timeout = float(job_timeout)
        self._stop = False
        self._worker_task: asyncio.Task | None = None
        self._in_flight: set[str] = set()
        # File jobs are enqueued once per service invocation; the sidecar
        # markers decide whether a single/watchdog job may run.
        self._file_seen: set[str] = set()

    async def run(self, exit_when_idle: bool = False) -> None:
        """Main loop: enqueue due jobs, worker executes them serially.

        With ``exit_when_idle`` the service drains every job that is due at
        startup and exits once the queue and worker are empty.  That is the
        daily-run mode: one scheduled start in the morning, no permanent
        daemon.
        """
        self._stop = False
        self._worker_task = asyncio.create_task(self._worker())
        try:
            while not self._stop:
                await self._enqueue_due()
                await self._enqueue_file_jobs()
                if exit_when_idle and self.queue.waitlist_size == 0 and not self.queue.is_running:
                    logger.info("No due jobs left; exiting because exit_when_idle is set")
                    break
                await asyncio.sleep(self.poll_interval)
        finally:
            self._stop = True
            if self._worker_task is not None:
                self._worker_task.cancel()
                try:
                    await self._worker_task
                except asyncio.CancelledError:
                    pass

    async def _enqueue_due(self) -> None:
        """Submit due, enabled, not-in-flight jobs to the run queue."""
        now = utcnow_iso()
        for row in self.storage.due_scheduled_jobs(now):
            job_id = row["id"]
            if job_id in self._in_flight:
                continue
            job = ScheduledJob(
                id=job_id,
                prompt=row["prompt"],
                condition=row["condition"],
                category=row["category"],
                mode=row["mode"],
                spec=ScheduleSpec(
                    trigger=row["trigger"],
                    trigger_value=row["trigger_value"],
                    every_unit=row["every_unit"],
                    repeats=row["repeats"],
                ),
                enabled=row["enabled"],
                next_run_at=row["next_run_at"],
                created_at=row["created_at"],
                last_run_at=row["last_run_at"],
                runs_done=row["runs_done"],
                last_status=row["last_status"],
                tz=local_timezone(),
                priority=row.get("priority") or "normal",
            )
            await self.queue.submit(job)
            self._in_flight.add(job_id)
            logger.info("Enqueued scheduled job %s (%s)", job_id, job.prompt)

    async def _enqueue_file_jobs(self) -> None:
        """Enqueue prompt files from prompts/single and prompts/watchdog.

        Single jobs are skipped once their ``.done`` marker exists; watchdog
        jobs are skipped when their sidecar says they already ran today.
        """
        for directory, mode in (
            (self.single_dir, "once"),
            (self.watchdog_dir, "watchdog"),
        ):
            for file_job in file_jobs.scan(directory, mode):
                path = file_job.path
                key = str(path.resolve())
                if key in self._file_seen:
                    continue
                if mode == "once" and file_jobs.is_done(path):
                    logger.info("Skipping completed single prompt %s", path.name)
                    self._file_seen.add(key)
                    continue
                if mode == "watchdog" and file_jobs.ran_today(path):
                    logger.info("Skipping watchdog %s (already ran today)", path.name)
                    self._file_seen.add(key)
                    continue
                job = ScheduledJob(
                    id=f"file:{key}",
                    prompt=file_job.prompt,
                    condition=file_job.condition,
                    category=file_job.category,
                    mode="once" if mode == "once" else "watchdog",
                    spec=ScheduleSpec(trigger="asap"),
                    enabled=True,
                    source_path=str(path),
                )
                await self.queue.submit(job)
                self._in_flight.add(job.id)
                self._file_seen.add(key)
                logger.info("Enqueued %s prompt %s", mode, path.name)

    async def _worker(self) -> None:
        """Pull jobs from the queue and run them one at a time."""
        while not self._stop:
            try:
                job = await asyncio.wait_for(self.queue.next_job(), timeout=1.0)
            except TimeoutError:
                continue
            try:
                await self._run_job(job)
            finally:
                self._in_flight.discard(job.id)
                await self.queue.done()

    async def _run_job(self, job: ScheduledJob) -> None:
        """Execute a single scheduled job and persist its result."""
        from src.domain.deal import Deal

        run_id = f"sched_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S_%f')}"
        self.storage.create_run(run_id, job.prompt, job.condition, job.category)
        now = utcnow_iso()
        status = "completed"
        total_deals = 0
        error = ""

        llm_client = None
        # Honour per-job priority: priority jobs unload foreign models and
        # take the slot; normal jobs wait for a quiet window, then fall
        # back to cloud APIs if LM Studio stays busy.
        priority = getattr(job, "priority", "normal")
        import os

        old_policy = os.environ.get("ADS_LOCAL_POLICY")
        if priority == "priority":
            os.environ["ADS_LOCAL_POLICY"] = "force"
        else:
            os.environ.pop("ADS_LOCAL_POLICY", None)
        try:
            async with self.make_searcher() as searcher:
                llm_client = getattr(searcher, "llm", None)
                deals = await asyncio.wait_for(
                    searcher.search(job.prompt, job.condition, job.category),
                    timeout=self.job_timeout,
                )
            deals = list(deals or [])
            total_deals = len(deals)
            for deal in deals:
                if isinstance(deal, Deal):
                    self.storage.save_deal(deal, run_id)
        except asyncio.TimeoutError:
            status = "failed"
            error = f"job timed out after {self.job_timeout:.0f}s"
            logger.exception("Scheduled job %s timed out", job.id)
        except Exception as exc:
            status = "failed"
            error = str(exc)
            logger.exception("Scheduled job %s failed", job.id)
        finally:
            import os

            if old_policy is None:
                os.environ.pop("ADS_LOCAL_POLICY", None)
            else:
                os.environ["ADS_LOCAL_POLICY"] = old_policy
            if llm_client is not None and self.release_after_job:
                try:
                    await llm_client.release_models()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Model release failed: %s", exc)
            self.storage.complete_run(run_id, total_deals, total_deals, status, error)
            job.advance(now, status)
            if job.source_path:
                # File jobs are not stored in scheduled_jobs; their sidecar
                # marker is the source of truth.
                if status == "completed":
                    path = Path(job.source_path)
                    if job.mode == "once":
                        file_jobs.mark_done(path, run_id)
                    else:
                        file_jobs.mark_watchdog_run(path, run_id)
            else:
                self.storage.mark_job_scheduled(
                    job_id=job.id,
                    next_run_at=job.next_run_at,
                    runs_done=job.runs_done,
                    last_status=job.last_status,
                    last_run_at=job.last_run_at,
                )
            logger.info(
                "Scheduled job %s finished: %s deals, status=%s, next_run_at=%s",
                job.id, total_deals, status, job.next_run_at,
            )
