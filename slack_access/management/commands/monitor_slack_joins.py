"""Read-only provider polling; output contains counts, never profile data."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from slack_access.join_feed_alert import alert_if_join_feed_silent
from slack_access.models import MonitorState
from slack_access.monitoring import BaselineRequired, poll_joins
from slack_access.slack_api import SlackReadError


class Command(BaseCommand):
    help = "Record Slack joins for the website approval report; never modify Slack."

    def handle(self, *args, **options):
        try:
            counts = poll_joins()
        except BaselineRequired:
            raise CommandError(
                "No roster baseline yet: run `manage.py slack_roster_baseline --import` first."
            ) from None
        except SlackReadError as error:
            raise CommandError(f"Slack monitoring failed: {error}") from None
        baseline_at = MonitorState.objects.values_list("baseline_at", flat=True).get(
            key="slack-joins"
        )
        if baseline_at is not None:
            alert_if_join_feed_silent(settings.SLACK_WORKSPACE_ID, baseline_at)
        self.stdout.write(" ".join(f"{key}={value}" for key, value in sorted(counts.items())))
