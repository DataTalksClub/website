"""Capture the complete Slack roster as the cutover baseline; output is aggregate only."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from slack_access import roster
from slack_access.slack_api import SlackReadError


class Command(BaseCommand):
    help = (
        "Read the complete Slack roster (read-only) and, with --import, store it as the "
        "baseline in protected database rows. Prints only counts, capture time and readback."
    )

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--dry-run", action="store_true", help="Fetch and count; no writes.")
        mode.add_argument("--import", dest="do_import", action="store_true")

    def _line(self, values):
        self.stdout.write(" ".join(f"{key}={value}" for key, value in sorted(values.items())))

    def handle(self, *args, **options):
        try:
            # The client raises before any request when the token/workspace is unset.
            export = roster.fetch()
        except SlackReadError as error:
            if options["do_import"]:
                record = roster.record_failure(self._workspace(), str(error))
                self.stdout.write(
                    f"snapshot={record.pk} complete=0 captured_at={record.captured_at.isoformat()}"
                )
            raise CommandError(f"Slack roster export failed: {error}") from None
        if options["dry_run"]:
            self.stdout.write("mode=dry-run complete=1")
            self._line(roster.dry_run(export))
            return
        snapshot, readback = roster.import_roster(export)
        self.stdout.write(
            f"mode=import snapshot={snapshot.pk} complete=1 baseline={int(snapshot.is_baseline)} "
            f"captured_at={snapshot.captured_at.isoformat()}"
        )
        self._line(snapshot.counts)
        self._line(readback)
        if not readback["readback_ok"]:
            raise CommandError("Readback counts differ from the export.")

    @staticmethod
    def _workspace():
        return getattr(settings, "SLACK_WORKSPACE_ID", "") or "unconfigured"
