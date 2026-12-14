"""The Slack join form's rules acknowledgement (three mandatory checkboxes)."""

from django.utils import timezone

from .forms import RULES_DOCUMENT_PATHS
from .models import RulesAcknowledgement


def record_acknowledgement(user):
    """Store that ``user`` ticked all three boxes now; the first timestamp is kept."""

    # One INSERT ... ON CONFLICT DO NOTHING: a repeat submit keeps the first row.
    RulesAcknowledgement.objects.bulk_create(
        [
            RulesAcknowledgement(
                user=user, acknowledged_at=timezone.now(), documents=list(RULES_DOCUMENT_PATHS)
            )
        ],
        ignore_conflicts=True,
    )
