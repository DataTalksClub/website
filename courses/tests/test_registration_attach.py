"""Opening a cohort attaches the campaign's waiting registrations to it.

Ported from CMP's staff registration reassignment (``38f2c11``/``4bbbd01``):
batched queryset updates, no per-row save, no email, idempotent.
"""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from courses.services import registration_attach
from courses.services.registration_attach import attach_unlinked_registrations
from courses.services.registration_campaigns import open_new_cohort, stop_registration
from courses.services.registration_counts import (
    public_course_registration_count,
    public_family_registration_count,
)


def _waiting(campaign: RegistrationCampaign, count: int, *, prefix: str = "wait") -> None:
    CourseRegistration.objects.bulk_create(
        [
            CourseRegistration(
                campaign=campaign,
                course=None,
                email=f"{prefix}-{index}@example.com",
                email_normalized=f"{prefix}-{index}@example.com",
                name="Synthetic Learner",
            )
            for index in range(count)
        ]
    )


def _count(result: Any) -> int:
    """The public count a registration-count lookup found (it must find one)."""

    assert result is not None
    return int(result.count)


class AttachOnOpenTests(TestCase):
    def setUp(self) -> None:
        self.previous = Cohort.objects.create(
            slug="synthetic-zoomcamp-2026",
            title="Synthetic 2026",
            description="Finished edition.",
            finished=True,
        )
        self.next = Cohort.objects.create(
            slug="synthetic-zoomcamp-2027",
            title="Synthetic 2027",
            description="Upcoming edition.",
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="synthetic-zoomcamp", title="Synthetic Zoomcamp"
        )
        # Registrations of the finished edition stay with it.
        CourseRegistration.objects.bulk_create(
            [
                CourseRegistration(
                    campaign=self.campaign,
                    course=self.previous,
                    email=f"old-{index}@example.com",
                    email_normalized=f"old-{index}@example.com",
                    name="Synthetic Learner",
                )
                for index in range(3)
            ]
        )
        _waiting(self.campaign, 7)

    def _waiting_count(self) -> int:
        return CourseRegistration.objects.filter(
            campaign=self.campaign, course__isnull=True
        ).count()

    def test_opening_a_cohort_attaches_waiting_registrations_without_side_effects(self) -> None:
        jobs_before = JobIntent.objects.count()

        open_new_cohort(self.campaign, self.next, actor_ref="test:operator")

        self.assertEqual(CourseRegistration.objects.filter(course=self.next).count(), 7)
        self.assertEqual(CourseRegistration.objects.filter(course=self.previous).count(), 3)
        self.assertFalse(CourseRegistration.objects.filter(course__isnull=True).exists())
        self.assertEqual(mail.outbox, [])
        # The only new intent is the self-paced rollover job, which enrolls
        # and emails rolled-over confirmed rows (courses.services.self_paced).
        self.assertEqual(
            JobIntent.objects.exclude(handler="courses.self_paced_rollover").count(),
            jobs_before,
        )
        self.campaign.refresh_from_db()
        self.assertEqual(_count(public_course_registration_count(self.campaign)), 7)

    def test_a_campaign_created_promoting_a_cohort_attaches_too(self) -> None:
        other = RegistrationCampaign.objects.create(slug="synthetic-other", title="Other")
        _waiting(other, 2, prefix="other")
        other.current_course = self.next
        other.save()

        self.assertEqual(
            CourseRegistration.objects.filter(campaign=other, course=self.next).count(), 2
        )
        # The first campaign's waiting list is not another campaign's.
        self.assertEqual(
            self._waiting_count(),
            7,
        )

    def test_reopening_is_idempotent_and_later_rows_land_directly(self) -> None:
        open_new_cohort(self.campaign, self.next, actor_ref="test:operator")
        self.campaign.refresh_from_db()
        CourseRegistration.objects.create(
            campaign=self.campaign, email="late@example.com", name="Synthetic Learner"
        )
        self.campaign.save()

        self.assertEqual(CourseRegistration.objects.filter(course=self.next).count(), 8)
        result = attach_unlinked_registrations(self.campaign, self.next, apply=True)
        self.assertEqual(result.attached, 0)

    def test_a_finished_cohort_never_collects_the_waiting_list(self) -> None:
        self.campaign.current_course = self.previous
        self.campaign.save()

        self.assertEqual(
            self._waiting_count(),
            7,
        )

    def test_stopping_registration_attaches_nothing(self) -> None:
        open_new_cohort(self.campaign, self.next, actor_ref="test:operator")
        stop_registration(self.campaign, actor_ref="test:operator")
        _waiting(self.campaign, 2, prefix="after-stop")

        self.assertEqual(
            self._waiting_count(),
            2,
        )

    def test_saving_other_fields_costs_no_lookup(self) -> None:
        self.campaign.title = "Renamed"
        with CaptureQueriesContext(connection) as queries:
            self.campaign.save(update_fields=("title", "updated_at"))
        self.assertEqual(len(queries), 1)

    def test_batches_are_bounded_statements(self) -> None:
        with patch.object(registration_attach, "DB_UPDATE_BATCH_SIZE", 3):
            with CaptureQueriesContext(connection) as queries:
                result = attach_unlinked_registrations(self.campaign, self.next, apply=True)

        self.assertEqual(result.attached, 7)
        updates = [q for q in queries if q["sql"].lstrip().upper().startswith("UPDATE")]
        self.assertEqual(len(updates), 3)  # ceil(7 / 3), never one per row

    def test_dry_run_writes_nothing(self) -> None:
        result = attach_unlinked_registrations(self.campaign, self.next, apply=False)

        self.assertEqual(result.unlinked_before, 7)
        self.assertEqual(result.campaign_total, 10)
        self.assertFalse(CourseRegistration.objects.filter(course=self.next).exists())


class AttachCommandTests(TestCase):
    def setUp(self) -> None:
        self.cohort = Cohort.objects.create(
            slug="synthetic-zoomcamp-2027", title="Synthetic 2027", description="Upcoming."
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="synthetic-zoomcamp", title="Synthetic Zoomcamp"
        )
        _waiting(self.campaign, 4)
        # The pre-existing state on production: the campaign was pointed at
        # the cohort without the waiting list following.
        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(current_course=self.cohort)

    def _run(self, *args: str) -> Any:
        out = StringIO()
        call_command("attach_unlinked_registrations", *args, stdout=out)
        return json.loads(out.getvalue())

    def test_list_dry_run_then_apply(self) -> None:
        listing = self._run("--list")
        self.assertEqual(listing[0]["unlinked"], 4)
        self.assertEqual(listing[0]["current_cohort"], "synthetic-zoomcamp-2027")

        dry = self._run("--campaign", "synthetic-zoomcamp", "--dry-run")
        self.assertEqual((dry["unlinked_before"], dry["attached"]), (4, 0))
        self.assertFalse(CourseRegistration.objects.filter(course=self.cohort).exists())

        applied = self._run("--campaign", "synthetic-zoomcamp", "--apply")
        self.assertEqual((applied["attached"], applied["cohort_count_after"]), (4, 4))
        again = self._run("--campaign", "synthetic-zoomcamp", "--apply")
        self.assertEqual(again["attached"], 0)

    def test_refuses_a_campaign_without_a_current_cohort(self) -> None:
        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(current_course=None)
        with self.assertRaises(CommandError):
            self._run("--campaign", "synthetic-zoomcamp", "--apply")


class RegistrationCountQueryBudgetTests(TestCase):
    def test_count_is_one_query_however_large_the_list(self) -> None:
        cohort = Cohort.objects.create(slug="synthetic-zoomcamp-2027", title="S", description="S")
        campaign = RegistrationCampaign.objects.create(slug="synthetic-zoomcamp", title="S")
        _waiting(campaign, 50)
        campaign.current_course = cohort
        campaign.save()
        campaign = RegistrationCampaign.objects.select_related("current_course").get(pk=campaign.pk)

        with self.assertNumQueries(1):
            self.assertEqual(_count(public_course_registration_count(campaign)), 50)
        with self.assertNumQueries(2):
            self.assertEqual(_count(public_family_registration_count(campaign, cohort.course)), 50)
