"""Diff the live sitemap against the last ping and submit changed URLs to IndexNow."""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.indexnow import ping_indexnow


class Command(BaseCommand):
    help = "Diff sitemap.xml against the last IndexNow ping and submit new or updated URLs."
    requires_system_checks = []

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--origin",
            default="",
            help="Canonical origin to ping (defaults to settings.CANONICAL_ORIGIN).",
        )
        parser.add_argument(
            "--wait-for-key",
            action="store_true",
            help="Wait for /<key>.txt to return HTTP 200 before pinging IndexNow.",
        )
        parser.add_argument(
            "--wait-timeout",
            type=float,
            default=90.0,
            help="Maximum seconds to wait for /<key>.txt when --wait-for-key is set.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Compute the sitemap diff without POSTing to IndexNow or saving state.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Submit every URL in the sitemap regardless of the last-ping snapshot.",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Exit non-zero if the ping fails (default logs errors and exits 0).",
        )

    def handle(self, *args, **options) -> None:
        del args
        explicit_origin = str(options["origin"] or "").strip()
        if not explicit_origin and not getattr(settings, "APEX_CUTOVER_ENABLED", False):
            self.stdout.write(
                "IndexNow ping skipped: DTC_APEX_CUTOVER is not enabled for this environment."
            )
            return

        result = ping_indexnow(
            origin=explicit_origin or None,
            dry_run=bool(options["dry_run"]),
            force=bool(options["force"]),
            wait_for_key=bool(options["wait_for_key"]),
            wait_timeout=float(options["wait_timeout"]),
        )

        if result.status == "submitted":
            statuses = ",".join(str(code) for code in result.http_statuses)
            self.stdout.write(
                f"IndexNow ping succeeded: submitted {result.submitted_count}/"
                f"{result.total_sitemap_urls} URLs (HTTP {statuses})."
            )
            return

        if result.status == "noop":
            self.stdout.write(
                f"IndexNow ping noop: 0 new/updated URLs out of {result.total_sitemap_urls}."
            )
            return

        if result.status == "dry_run":
            self.stdout.write(
                f"IndexNow ping dry-run: would submit {result.submitted_count}/"
                f"{result.total_sitemap_urls} URLs."
            )
            return

        if result.status == "skipped":
            self.stdout.write(f"IndexNow ping skipped: {result.error}")
            return

        message = f"IndexNow ping failed (non-fatal): {result.error}"
        self.stderr.write(message)
        if options["strict"]:
            raise CommandError(message)
