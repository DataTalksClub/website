from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS
from django.db.models import Count, Sum

from courses.models.wrapped import WrappedShare, WrappedShareCount


class Command(BaseCommand):
    help = "Print the retained Wrapped opt-ins, revocations and campaign activity for a year."

    def add_arguments(self, parser):
        parser.add_argument("year", type=int)

    def handle(self, *args, **options):
        year = options["year"]
        lifecycle = (
            WrappedShare.objects.using(DEFAULT_DB_ALIAS)
            .filter(year=year)
            .aggregate(created=Count("pk"), stopped=Count("revoked_at"))
        )
        counts = (
            WrappedShareCount.objects.using(DEFAULT_DB_ALIAS)
            .filter(year=year)
            .values("metric", "channel")
            .annotate(total=Sum("count"))
        )
        totals = {(row["metric"], row["channel"]): row["total"] for row in counts}
        self.stdout.write(f"Wrapped {year} share totals")
        self.stdout.write(f"Public links created: {lifecycle['created']}")
        self.stdout.write(f"Public links stopped: {lifecycle['stopped']}")
        self.stdout.write(
            f"Public links not revoked: {lifecycle['created'] - lifecycle['stopped']}"
        )
        self.stdout.write("")
        self.stdout.write(f"{'Channel':<23} {'Share clicks':>12} {'Card PNGs':>12} {'Plays':>12}")
        metrics = tuple(WrappedShareCount.Metric)
        for channel in WrappedShareCount.Channel:
            row = [totals.get((metric, channel), 0) for metric in metrics]
            self.stdout.write(f"{channel.label:<23} {row[0]:>12} {row[1]:>12} {row[2]:>12}")
        row = [
            sum(totals.get((metric, channel), 0) for channel in WrappedShareCount.Channel)
            for metric in metrics
        ]
        self.stdout.write(f"{'Total':<23} {row[0]:>12} {row[1]:>12} {row[2]:>12}")
