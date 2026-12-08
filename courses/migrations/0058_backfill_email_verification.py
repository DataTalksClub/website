"""Seed one verification row per address from the confirmation clicks we can prove.

Intake 196ce58e.  Evidence follows ``_docs/specs/email-verification-and-list-quality.md``
("What counts as confirmation"), checked against production on 2026-12-08:

* a course registration confirmed after the CMP backfill window
  (2026-10-24 18:52-19:10 UTC) -- a backfill stamp is not a click;
* but never a Mailchimp/historical import row (``source`` ``mc-*``: its
  ``email_confirmation_confirmed_at`` is a copy of ``created_at``), and never a
  row that was confirmed in the same second it was created unless a
  confirmation email went out for it (``email_confirmation_sent_at``): those
  were confirmed at once from an allauth flag, which a social sign-in also sets
  (a new visitor's confirmed-at-creation row is covered by the next rule);
* a new visitor's completed pending registration (its emailed link was clicked).

An address with an outstanding confirmation email keeps its ``requested_at``,
so a registration made right after the deploy does not send a second one.
Nothing is sent by this migration.
"""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import migrations
from django.db.models import F, Max, Min, Q

CMP_BACKFILL_WINDOW_END = datetime(2026, 10, 24, 19, 10, tzinfo=dt_timezone.utc)
REQUEST_LOOKBACK = timedelta(days=7)
BATCH = 2000


def seed_email_verifications(apps, schema_editor):
    CourseRegistration = apps.get_model("courses", "CourseRegistration")
    PendingCourseRegistration = apps.get_model("courses", "PendingCourseRegistration")
    EmailVerification = apps.get_model("courses", "EmailVerification")
    alias = schema_editor.connection.alias
    now = datetime.now(dt_timezone.utc)

    confirmed: dict[str, datetime] = {}

    def note_confirmed(email, at):
        if email and at and (email not in confirmed or at < confirmed[email]):
            confirmed[email] = at

    second = timedelta(seconds=1)
    clicked = (
        CourseRegistration.objects.using(alias)
        .filter(
            email_confirmed=True,
            email_confirmation_confirmed_at__gt=CMP_BACKFILL_WINDOW_END,
        )
        .exclude(source__startswith="mc-")
        .filter(
            Q(email_confirmation_sent_at__isnull=False)
            | Q(email_confirmation_confirmed_at__gte=F("created_at") + second)
            | Q(email_confirmation_confirmed_at__lte=F("created_at") - second)
        )
        .values("email_normalized")
        .annotate(first=Min("email_confirmation_confirmed_at"))
    )
    for row in clicked.iterator(chunk_size=BATCH):
        note_confirmed(row["email_normalized"], row["first"])
    completed = (
        PendingCourseRegistration.objects.using(alias)
        .filter(completed_at__isnull=False)
        .values("email_normalized")
        .annotate(first=Min("completed_at"))
    )
    for row in completed.iterator(chunk_size=BATCH):
        note_confirmed(row["email_normalized"], row["first"])

    requested: dict[str, datetime] = {}
    since = now - REQUEST_LOOKBACK
    waiting = (
        CourseRegistration.objects.using(alias)
        .filter(email_confirmed=False, email_confirmation_sent_at__gte=since)
        .values("email_normalized")
        .annotate(last=Max("email_confirmation_sent_at"))
    )
    for row in waiting.iterator(chunk_size=BATCH):
        requested[row["email_normalized"]] = row["last"]
    pending = (
        PendingCourseRegistration.objects.using(alias)
        .filter(completed_at__isnull=True, expires_at__gt=now, last_sent_at__gte=since)
        .values("email_normalized")
        .annotate(last=Max("last_sent_at"))
    )
    for row in pending.iterator(chunk_size=BATCH):
        email = row["email_normalized"]
        if email not in requested or row["last"] > requested[email]:
            requested[email] = row["last"]

    rows = []
    for email in sorted(set(confirmed) | set(requested)):
        if not email:
            continue
        at = confirmed.get(email)
        rows.append(
            EmailVerification(
                email_normalized=email,
                confirmed_at=at,
                confirmed_by="backfill" if at else "",
                requested_at=None if at else requested.get(email),
            )
        )
    EmailVerification.objects.using(alias).bulk_create(
        rows, batch_size=BATCH, ignore_conflicts=True
    )


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0057_email_verification"),
    ]

    operations = [
        migrations.RunPython(
            seed_email_verifications,
            reverse_code=migrations.RunPython.noop,
            elidable=True,
        ),
    ]
