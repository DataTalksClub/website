"""Poll durable jobs without bootstrapping Django again on every empty tick."""

import logging
import signal
import threading
import time
from datetime import datetime

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection

from core import page_refresh_process
from core.job_handoffs import poll_handoffs
from core.safe_logging import safe_traceback
from core.worker_healthcheck import touch_worker_heartbeat
from core.worker_priority import run_priority_due
from core.worker_schedules import SCHEDULE_DISPATCH_STEP, dispatch_due_schedules
from core.worker_steps import record_step_failure
from events.launch_mail import recover_launches_from_old_workers

logger = logging.getLogger(__name__)
LAUNCH_RECOVERY_STEP = "launch-recovery"


class Command(BaseCommand):
    help = "Run the dedicated domain worker with a ten-second polling pause"
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--check",
            action="store_true",
            help="Exit 0 when the job-intent table is reachable, else non-zero.",
        )

    def handle(self, *args, **options):
        if options.get("check"):
            self._check()
            return
        # The site's one public page refresher lives here, not in the web
        # replicas (intake e232976d); it restarts with this container.
        page_refresh_process.start("worker", logger=logger)
        stop_requested = False
        in_tick = False
        installed_handler = False
        previous_handler = None
        stop_handoffs = threading.Event()
        handoffs = None
        committed_fires: dict[str, datetime] = {}
        if threading.current_thread() is threading.main_thread():
            previous_handler = signal.getsignal(signal.SIGTERM)

            def _handle_sigterm(_signum, _frame):
                nonlocal stop_requested
                stop_requested = True
                stop_handoffs.set()
                if not in_tick:
                    raise SystemExit(0)

            signal.signal(signal.SIGTERM, _handle_sigterm)
            installed_handler = True
        try:
            if getattr(settings, "RELAY_JOB_WORKER_HANDOFF", False):
                poller = threading.Thread(
                    target=poll_handoffs, args=(stop_handoffs,), name="relay-handoffs", daemon=True
                )
                poller.start()
                handoffs = poller
            while not stop_requested:
                in_tick = True
                close_old_connections()
                touch_worker_heartbeat()
                # Two steps, each with its own guard: a failing launch
                # recovery must not stop every schedule.  The heartbeat above
                # only proves the loop turns, so a failure here is stored as a
                # dead job for the dead-work notice (core.worker_steps).
                try:
                    recover_launches_from_old_workers()
                except Exception as error:
                    record_step_failure(LAUNCH_RECOVERY_STEP, error)
                try:
                    dispatch_due_schedules(committed_fires=committed_fires)
                except Exception as error:
                    record_step_failure(SCHEDULE_DISPATCH_STEP, error)
                try:
                    # Deadline ticks first: a bulk reminder/mail batch queued
                    # earlier must not hold the per-minute livestream
                    # reconcile behind it. Reuses the durable claim/lease
                    # path; jobs_run_due below skips what is already done.
                    # No heartbeat touch here: liveness stays honest, the
                    # stall check proves deadline progress.
                    run_priority_due()
                except Exception as error:
                    logger.error(
                        "worker priority failed (%s); retry next poll",
                        type(error).__name__,
                        extra={"exception_type": type(error).__name__},
                    )
                for name in ("jobs_run_due", "jobs_sweep"):
                    if stop_requested:
                        break
                    try:
                        call_command(
                            name,
                            limit=100,
                            skip_checks=True,
                            stdout=self.stdout,
                            stderr=self.stderr,
                        )
                    except Exception as error:
                        # Preserve the former shell loop's per-command retry.
                        # Safe frame locations help diagnose it without logging
                        # exception text, which may hold job data or credentials.
                        logger.error(
                            "%s failed (%s); retry next poll",
                            name,
                            type(error).__name__,
                            extra={
                                "exception_type": type(error).__name__,
                                "traceback": safe_traceback(
                                    (type(error), error, error.__traceback__)
                                ),
                            },
                        )
                in_tick = False
                if stop_requested:
                    break
                time.sleep(10)
        finally:
            if handoffs is not None:
                stop_handoffs.set()
                handoffs.join(timeout=5)
            if installed_handler and previous_handler is not None:
                signal.signal(signal.SIGTERM, previous_handler)

    def _check(self):
        # Compose/worker healthcheck: prove the worker can reach the durable
        # job table. No job data is printed; any failure exits non-zero.
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 FROM cb_jobs_jobintent LIMIT 1")
                cursor.fetchone()
        except Exception as error:
            raise SystemExit(f"jobs_worker unhealthy ({type(error).__name__})") from error
        self.stdout.write("jobs_worker ok")
