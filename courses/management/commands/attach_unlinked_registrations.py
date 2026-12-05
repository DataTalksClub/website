"""Attach a campaign's waiting registrations to the cohort it promotes.

    uv run --frozen python manage.py attach_unlinked_registrations \
        --campaign de-zoomcamp --dry-run
    uv run --frozen python manage.py attach_unlinked_registrations \
        --campaign de-zoomcamp --apply

Opening a cohort on a campaign attaches its waiting (cohort-less)
registrations automatically (``RegistrationCampaign.save``).  This command is
the same operation for a campaign whose cohort was opened before that
behaviour existed, so its waiting list is still unattached.  It targets the
campaign's own ``current_course`` -- there is no way to name another cohort --
and refuses a campaign that promotes none, or promotes a finished one.

``--list`` prints every campaign with its current cohort and the number of
waiting registrations, without writing, so a run never touches a campaign
that was not listed first.  Output is aggregate counts only.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q

from courses.models.cohort import RegistrationCampaign
from courses.services.registration_attach import attach_unlinked_registrations


class Command(BaseCommand):
    help = "Attach a campaign's cohort-less registrations to its current cohort."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--campaign", help="Registration campaign slug, e.g. de-zoomcamp.")
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--list", action="store_true", help="List campaigns; write nothing.")
        mode.add_argument("--dry-run", action="store_true", help="Report counts; write nothing.")
        mode.add_argument("--apply", action="store_true", help="Attach (idempotent).")

    def handle(self, *args, **options) -> None:
        if options["list"]:
            self.stdout.write(json.dumps(_campaign_listing(), indent=2, sort_keys=True))
            return
        slug = options["campaign"]
        if not slug:
            raise CommandError("--campaign is required with --dry-run or --apply")
        campaign = (
            RegistrationCampaign.objects.select_related("current_course").filter(slug=slug).first()
        )
        if campaign is None:
            raise CommandError(f"no registration campaign {slug!r}")
        cohort = campaign.current_course
        if cohort is None:
            raise CommandError(f"campaign {slug!r} promotes no cohort; open one first")
        if cohort.finished:
            raise CommandError(f"campaign {slug!r} promotes a finished cohort; refusing")
        result = attach_unlinked_registrations(campaign, cohort, apply=options["apply"])
        report = {"mode": "apply" if options["apply"] else "dry-run", **result.as_dict()}
        self.stdout.write(json.dumps(report, indent=2, sort_keys=True))


def _campaign_listing() -> list[dict]:
    rows = (
        RegistrationCampaign.objects.select_related("current_course")
        .annotate(
            total=Count("registrations"),
            unlinked=Count("registrations", filter=Q(registrations__course__isnull=True)),
        )
        .order_by("id")
    )
    return [
        {
            "campaign": campaign.slug,
            "is_active": campaign.is_active,
            "current_cohort": campaign.current_course.slug if campaign.current_course else None,
            "current_cohort_finished": (
                campaign.current_course.finished if campaign.current_course else None
            ),
            "registrations": campaign.total,
            "unlinked": campaign.unlinked,
        }
        for campaign in rows
    ]
