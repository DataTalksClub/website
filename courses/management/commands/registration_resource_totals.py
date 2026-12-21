"""Report post-registration resource activity in the same UTC date window."""

from datetime import UTC, date, datetime, time, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Sum
from django.utils import timezone

from accounts.models import RegistrationResourceCount
from accounts.services.registration_resource import SLUG
from courses.models import CourseRegistration


class Command(BaseCommand):
    help = "Report confirmation-card counts and rates per 1,000 confirmed registrations."

    def add_arguments(self, parser):
        parser.add_argument("--since", type=date.fromisoformat, required=True, help="First UTC day")
        parser.add_argument("--through", type=date.fromisoformat, help="Last UTC day (inclusive)")

    def handle(self, *args, **options):
        since = options["since"]
        through = options["through"] or timezone.now().astimezone(UTC).date()
        if through < since or through == date.max:
            raise CommandError("--through must be on or after --since and earlier than 9999-12-31.")

        start = datetime.combine(since, time.min, tzinfo=UTC)
        end = datetime.combine(through + timedelta(days=1), time.min, tzinfo=UTC)
        registrations = CourseRegistration.objects.filter(
            email_confirmed=True,
            email_confirmation_confirmed_at__gte=start,
            email_confirmation_confirmed_at__lt=end,
        ).count()
        totals = dict(
            RegistrationResourceCount.objects.filter(
                resource_slug=SLUG, day__range=(since, through)
            )
            .values("metric")
            .annotate(count=Sum("total"))
            .values_list("metric", "count")
        )

        self.stdout.write(f"{SLUG} | {since} through {through} UTC")
        self.stdout.write(f"Confirmed registrations: {registrations:,}")
        for metric in RegistrationResourceCount.Metric:
            count = totals.get(metric, 0)
            rate = f"{count * 1_000 / registrations:,.2f}" if registrations else "n/a"
            self.stdout.write(f"{metric.label}: {count:,}    Per 1,000 registrations: {rate}")
