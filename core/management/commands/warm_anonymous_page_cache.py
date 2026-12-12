"""Render the release's long-tail anonymous pages into the shared page cache."""

from __future__ import annotations

import os
import time

from django.core.management.base import BaseCommand

from core.page_cache_warm import DEFAULT_MAX_PAGES, DEFAULT_MAX_SECONDS, warm_release


class Command(BaseCommand):
    help = (
        "Warm the anonymous page cache for the running release (recent public paths, "
        "shared lessons, podcast episodes and transcripts). A newer release's warm "
        "stops an older one. "
        "One run per release."
    )
    requires_system_checks = []

    def add_arguments(self, parser) -> None:
        parser.add_argument("--delay", type=float, default=0.0, help="Seconds to wait first.")
        parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
        parser.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS)
        parser.add_argument(
            "--pause", type=float, default=0.02, help="Seconds to pause between pages."
        )
        parser.add_argument(
            "--nice", type=int, default=0, help="Lower this process's CPU priority by N."
        )
        parser.add_argument(
            "--no-claim",
            action="store_true",
            help="Warm even if another process already claimed this release.",
        )

    def handle(self, *args, **options) -> None:
        del args
        if options["nice"] > 0:
            try:
                os.nice(int(options["nice"]))
            except OSError:
                pass
        if options["delay"] > 0:
            time.sleep(float(options["delay"]))
        result = warm_release(
            max_pages=int(options["max_pages"]),
            max_seconds=float(options["max_seconds"]),
            pause_seconds=float(options["pause"]),
            claim=not options["no_claim"],
        )
        if result.claimed:
            # The cohort dashboards' shared values (not page-cached: intake 2a615bbd).
            from courses.views.dashboard import warm_cohort_dashboards

            dashboards = warm_cohort_dashboards()
            self.stdout.write(
                "dashboards built={built} already={already} failed={failed}".format(**dashboards)
            )
        self.stdout.write(
            f"claimed={result.claimed} candidates={result.candidates} stored={result.stored} "
            f"refreshed={result.refreshed} "
            f"already_cached={result.already_cached} not_stored={result.not_stored} "
            f"failed={result.failed} attempted={result.attempted} "
            f"podcast_candidates={result.podcast_candidates} podcast_ready={result.podcast_ready} "
            f"seconds={result.seconds} cpu_seconds={result.cpu_seconds} "
            f"stopped_early={result.stopped_early} superseded={result.superseded}"
        )
