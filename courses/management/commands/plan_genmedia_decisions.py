"""Read-only preview of the nightly GenMedia application decisions."""

import json
from collections import Counter

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from courses.genmedia_approval import Decision, plan_pending_registrations
from courses.genmedia_policy import CAMPAIGN_SLUG, DECISION_COHORT_SLUG


class Command(BaseCommand):
    help = "Preview GenMedia decisions by registration ID without applying or emailing them."

    def handle(self, *args, **options):
        plan = plan_pending_registrations()
        now = timezone.now()
        self.stdout.write(
            json.dumps(
                {
                    "as_of": now.isoformat(),
                    "campaign": CAMPAIGN_SLUG,
                    "cohort": DECISION_COHORT_SLUG,
                    "total_registrations": plan.total_registrations,
                    "pending_count": len(plan.entries),
                    "stopped_at_limit": plan.stopped_at_limit,
                    "scheduled_decisions_enabled": settings.GENMEDIA_NIGHTLY_DECISIONS_ENABLED,
                    "counts": dict(Counter(entry.decision.value for entry in plan.entries)),
                    "entries": [
                        {
                            "registration_id": entry.registration_id,
                            "created_at": entry.created_at.isoformat(),
                            "age_seconds": int((now - entry.created_at).total_seconds()),
                            "decision": entry.decision.value,
                            "mail_purpose": entry.decision.mail_purpose,
                            "cohort_full": entry.decision == Decision.COHORT_FULL,
                        }
                        for entry in plan.entries
                    ],
                },
                sort_keys=True,
            )
        )
