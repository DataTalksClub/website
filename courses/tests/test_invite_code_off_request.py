"""A learner's invite code is created off the request (intake 8885c3d4).

Production, 10 Dec 2026: 27 of 220 signed-in cohort-page views sent about
five statements to the primary, because ``invite_code_for`` inserted the
learner's invite code on their first view and the rest of the request then
read the primary.  Pages now only read the code; the registration's job
creates it, the worker gives one to every confirmed registrant without one
(existing learners), and only the member's own invite page may still create
it on demand.
"""

from __future__ import annotations

from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import User
from courses.invite_code_jobs import INVITE_CODES_SCHEDULE
from courses.models import CourseRegistration, InviteCode
from courses.services.invite_links import (
    create_missing_invite_codes,
    invite_code_for,
    stored_invite_code,
)
from courses.services.registration_flow import run_registration_created
from courses.tests.test_homework_project_page_reads import _app_queries, primary_routing
from courses.tests.test_invite_links import InviteLinkTestBase, _confirmed_registration


class CohortPageInviteCodeTests(InviteLinkTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.learner = User.objects.create_user(
            username="no-code-yet", email="no-code-yet@example.com", password="test"
        )
        _confirmed_registration(self.campaign, self.learner)
        self.client.force_login(self.learner)

    def _first_view(self):
        self.client.get(self.family_url())  # warms process caches, writes nothing either
        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.course_url())
        self.assertEqual(response.status_code, 200)
        inserts = [
            sql for sql in _app_queries(captured) if sql.lstrip().upper().startswith("INSERT")
        ]
        return response, primary, inserts

    def test_first_cohort_view_without_a_code_inserts_nothing(self) -> None:
        response, primary, inserts = self._first_view()

        self.assertEqual(inserts, [])
        self.assertEqual(primary, [])
        self.assertIsNone(stored_invite_code(self.learner))
        self.assertIsNone(response.context["invite_link"])

    def test_the_worker_gives_existing_learners_a_code_the_page_then_reads(self) -> None:
        unconfirmed = User.objects.create_user(
            username="unconfirmed", email="unconfirmed@example.com", password="test"
        )
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.campaign.current_course,
            user=unconfirmed,
            email=unconfirmed.email,
            name="Unconfirmed",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=False,
        )
        inviter_code = self.code

        self.assertEqual(create_missing_invite_codes(), 1)

        code = stored_invite_code(self.learner)
        self.assertRegex(code or "", r"^[a-z2-9]{8}$")
        self.assertIsNone(stored_invite_code(unconfirmed))
        self.assertEqual(stored_invite_code(self.inviter), inviter_code)
        self.assertEqual(create_missing_invite_codes(), 0)

        response, primary, inserts = self._first_view()
        self.assertEqual((inserts, primary), ([], []))
        self.assertTrue(response.context["invite_link"].url.endswith(f"?ref={code}"))

    def test_the_sweep_skips_a_collision_and_retries_next_run(self) -> None:
        with mock.patch("courses.services.invite_links._new_code", return_value=self.code):
            self.assertEqual(create_missing_invite_codes(), 1)
        self.assertIsNone(stored_invite_code(self.learner))

        self.assertEqual(create_missing_invite_codes(), 1)
        self.assertIsNotNone(stored_invite_code(self.learner))

    def test_worker_backfills_a_confirmed_registration_matched_only_by_email(self) -> None:
        CourseRegistration.objects.filter(user=self.learner).update(user=None)
        self.assertEqual(create_missing_invite_codes(), 1)

        code = stored_invite_code(self.learner)
        self.assertIsNotNone(code)
        response, primary, inserts = self._first_view()
        self.assertEqual((inserts, primary), ([], []))
        self.assertTrue(response.context["invite_link"].url.endswith(f"?ref={code}"))

    def test_the_sweep_reaches_confirmed_members_past_unconfirmed_ones(self) -> None:
        # Regression: the sweep must cap *after* matching confirmed
        # registrations.  Slicing the first `limit` code-less members up front
        # starved every confirmed member past the window (prod copy: the first
        # 500 code-less members by pk have no confirmed registration at all,
        # so the sweep returned 0 forever while newer confirmed members with
        # higher pks never got a code).
        invite_code_for(self.learner)
        unconfirmed = [
            User.objects.create_user(
                username=f"early-{index}",
                email=f"early-{index}@example.com",
                password="test",
            )
            for index in range(5)
        ]
        linked_member = User.objects.create_user(
            username="late-linked", email="late-linked@example.com", password="test"
        )
        _confirmed_registration(self.campaign, linked_member)
        email_member = User.objects.create_user(
            username="late-email", email="late-email@example.com", password="test"
        )
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.campaign.current_course,
            user=None,
            email=email_member.email,
            name="Late Email",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
        )

        self.assertEqual(create_missing_invite_codes(limit=2), 2)

        self.assertIsNotNone(stored_invite_code(linked_member))
        self.assertIsNotNone(stored_invite_code(email_member))
        for member in unconfirmed:
            self.assertIsNone(stored_invite_code(member))
        self.assertEqual(create_missing_invite_codes(limit=2), 0)

    def test_the_sweep_runs_on_the_worker(self) -> None:
        from community_base.jobs.registry import registered_schedules

        from core.tests import test_bootstrap_context

        definition = {item.name: item for item in registered_schedules()}[INVITE_CODES_SCHEDULE]
        self.assertEqual(definition.cron, "*/10 * * * *")
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {INVITE_CODES_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_own_invite_page_still_creates_a_missing_code(self) -> None:
        response = self.client.get(
            reverse("cohort_referrals", args=[self.family.slug, self.course.identifier])
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(stored_invite_code(self.learner))


class InviteSweepQueryBudgetTests(InviteLinkTestBase):
    """The 10-minute invite-code sweep stays at three statements, not per-user subplans.

    Prod 2026-12-13: the ``Exists(linked) | Exists(by_email)`` sweep evaluated
    two correlated subplans per user (1.8 s on 35k users / 196k registrations)
    on every worker tick inside ``POST /internal/jobs/run``.  The sweep now
    runs two capped probes -- distinct confirmed ``user_id``s without a code,
    and code-less members matching a confirmed registration by email -- plus
    one bulk insert (none when nobody is missing a code).
    """

    def test_sweep_cost_is_constant_in_member_count(self) -> None:
        for index in range(5):
            member = User.objects.create_user(
                username=f"sweep-{index}", email=f"sweep-{index}@example.com", password="test"
            )
            _confirmed_registration(self.campaign, member)

        with self.assertNumQueries(3):
            self.assertEqual(create_missing_invite_codes(), 5)

        with self.assertNumQueries(2):
            self.assertEqual(create_missing_invite_codes(), 0)


class RegistrationJobInviteCodeTests(InviteLinkTestBase):
    def test_the_registration_job_creates_the_code(self) -> None:
        member = User.objects.create_user(
            username="new-member", email="new-member@example.com", password="test"
        )
        registration = _confirmed_registration(self.campaign, member)
        self.assertIsNone(stored_invite_code(member))

        with mock.patch("courses.services.registration_flow._send_created_effects") as effects:
            self.assertEqual(run_registration_created(registration.pk, "registered"), "sent")

        effects.assert_called_once()
        self.assertIsNotNone(stored_invite_code(member))
        # A retried job keeps the code.
        code = stored_invite_code(member)
        with mock.patch("courses.services.registration_flow._send_created_effects"):
            run_registration_created(registration.pk, "registered")
        self.assertEqual(stored_invite_code(member), code)
        self.assertEqual(InviteCode.objects.filter(user=member).count(), 1)

    def test_an_emailed_registration_without_an_account_gets_no_code(self) -> None:
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.campaign.current_course,
            email="guest@example.com",
            name="Guest",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
        )
        before = InviteCode.objects.count()

        with mock.patch("courses.services.registration_flow._send_created_effects"):
            run_registration_created(registration.pk, "confirmation")

        self.assertEqual(InviteCode.objects.count(), before)
