"""Check or open a single retry window for a prepared isolated rehearsal."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from event_livestream.dapier import DapierError
from event_livestream.rehearsal_retry import retry_rehearsal
from event_livestream.rehearsals import RehearsalError, _safe_error_text


class Command(BaseCommand):
    help = (
        "Check retry eligibility for an expired isolated rehearsal, or open its only retry window."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("rehearsal_id", type=uuid.UUID)
        parser.add_argument(
            "--open", action="store_true", help="Open the 15-minute window after readback."
        )

    def handle(self, *args, **options) -> None:
        try:
            result = retry_rehearsal(options["rehearsal_id"], open_window=options["open"])
        except RehearsalError as error:
            raise CommandError(str(error)) from None
        except DapierError as error:
            detail = _safe_error_text(f"{error.code}. {error.message}")
            raise CommandError(f"Provider retry readback refused. {detail}") from None
        self.stdout.write(json.dumps(result))
