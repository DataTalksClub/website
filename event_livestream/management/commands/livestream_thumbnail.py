"""Put an event's own poster on its existing broadcast, now.

``manage.py livestream_thumbnail <event content id>`` renders the event's
1280x720 YouTube poster and uploads it through Dapier as the thumbnail of the
broadcast the event's livestream row holds.  The same repair the per-minute
tick makes, for a broadcast prepared before thumbnails were set.  Prints only
whether it is set.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from event_livestream.models import EventLivestream
from event_livestream.services import ensure_thumbnail


class Command(BaseCommand):
    help = "Upload the event poster as the thumbnail of the event's broadcast."

    def add_arguments(self, parser) -> None:
        parser.add_argument("event_id", help="The event's content id (uuid).")

    def handle(self, *args, **options) -> None:
        with transaction.atomic():
            row = (
                EventLivestream.objects.select_for_update()
                .select_related("event")
                .filter(event__content_id=options["event_id"])
                .first()
            )
            if row is None or not row.broadcast_id:
                raise CommandError("The event has no prepared broadcast.")
            row.thumbnail_sha256 = ""
            row.thumbnail_attempted_at = None
            ok = ensure_thumbnail(row, row.event, timezone.now())
            row.save()
        self.stdout.write(
            f"thumbnail set: {ok}" + (f" ({row.thumbnail_error})" if row.thumbnail_error else "")
        )
