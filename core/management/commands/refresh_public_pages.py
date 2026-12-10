"""Keep the course family pages' shared halves and anonymous pages fresh (long-running)."""

from __future__ import annotations

import os
import time

from django.core.management.base import BaseCommand

from core.public_page_refresh import TICK_SECONDS, refresh_once, run_forever


class Command(BaseCommand):
    help = (
        "Renew the course family pages' shared public halves and anonymous pages "
        "before they expire (see core/public_page_refresh.py). Runs until killed."
    )
    requires_system_checks = []

    def add_arguments(self, parser) -> None:
        parser.add_argument("--delay", type=float, default=0.0, help="Seconds to wait first.")
        parser.add_argument("--tick", type=float, default=TICK_SECONDS)
        parser.add_argument(
            "--nice", type=int, default=0, help="Lower this process's CPU priority by N."
        )
        parser.add_argument("--once", action="store_true", help="One forced refresh, then exit.")

    def handle(self, *args, **options) -> None:
        del args
        if options["nice"] > 0:
            try:
                os.nice(int(options["nice"]))
            except OSError:
                pass
        if options["once"]:
            result = refresh_once(force=True)
            self.stdout.write(
                f"refreshed={result.refreshed} entries={result.entries} "
                f"pages_stored={result.pages_stored} pages_failed={result.pages_failed} "
                f"seconds={result.seconds}"
            )
            return
        if options["delay"] > 0:
            time.sleep(float(options["delay"]))
        run_forever(tick_seconds=float(options["tick"]))
