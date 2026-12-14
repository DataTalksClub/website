"""Query budgets for the Slack speed routes (intake: p95 5 s on the list GET).

``GET /studio/slack/applications/`` made ~24 statements (16 on the primary:
the staff-session touch and the list audit pin the queue context and the
render to the primary) and ``review_queue_context`` read the same profile
rows twice. ``POST /slack`` made ~20 primary statements with the membership
predicate alone costing four. These tests pin the statement counts and the
standby routing that moved the reads back off the primary.
"""

from typing import Any, ClassVar
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.studio_test_support import authenticated_studio_client
from core.db_router import _reads_replica_until_write
from core.runtime_config import reset_runtime_settings_cache, runtime_setting_snapshot
from slack_access import moderator_decisions
from slack_access.existing_member import current_member
from slack_access.models import Application, Membership, MonitorState, RosterMember


def _person(name, *, verified=True, staff=False):
    user = get_user_model().objects.create_user(
        username=f"speed-{name}",
        email=f"dev+speed-{name}@dtcdev.click",
        password="x-unused-123",
        is_staff=staff,
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
    return user


def _reviewer(name="reviewer"):
    from django.contrib.auth.models import Permission as Perm

    user = _person(name, staff=True)
    content_type = ContentType.objects.get(app_label="slack_access", model="application")
    user.user_permissions.add(
        Perm.objects.get(content_type=content_type, codename="review_applications")
    )
    return user


class SlackSpeedReviewTests(TestCase):
    reviewer: ClassVar[Any]

    @classmethod
    def setUpTestData(cls):
        cls.reviewer = _reviewer()
        MonitorState.objects.get_or_create(key="graph")

    def _review_queries(self):
        client = authenticated_studio_client(self.reviewer)
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(reverse("studio:slack-review"))
        self.assertEqual(response.status_code, 200)
        return ctx

    def test_review_lists_five_applications_within_budget(self):
        for index in range(5):
            Application.objects.create(user=_person(f"listed{index}"))
        self._review_queries()  # Warms per-process caches, like production workers.
        client = authenticated_studio_client(self.reviewer)
        # 772b8f24 coalesced staff nav permission checks into 1 query (14 -> 11).
        with self.assertNumQueries(11):
            response = client.get(reverse("studio:slack-review"))
        self.assertEqual(response.status_code, 200)

    def test_review_reuses_preloaded_profiles_and_confirmed_memberships(self):
        from django.utils import timezone

        from courses.models.learner_profile import LearnerProfile
        from slack_access import request_details

        applicant = _person("preloaded0")
        applicant.first_name = "Ada"
        applicant.last_name = "Lovelace"
        applicant.save(update_fields=["first_name", "last_name"])
        LearnerProfile.objects.create(
            user=applicant,
            about_me="Analytical engine bio",
            company_name="Babbage Labs",
            linkedin_url="https://www.linkedin.com/in/adalovelace/",
        )
        Application.objects.create(user=applicant)
        membership = Membership.objects.create(user=applicant, slack_user_id="UPRELOAD1")
        RosterMember.objects.create(
            workspace_id="TSPEEDTEST1",
            slack_user_id="UPRELOAD1",
            membership=membership,
            slack_state=RosterMember.SlackState.ACTIVE,
            baseline_validated=True,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )
        client = authenticated_studio_client(self.reviewer)
        with patch.object(
            request_details, "review_profiles", wraps=request_details.review_profiles
        ) as profiles:
            response = client.get(reverse("studio:slack-review"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(profiles.call_count, 0)
        self.assertContains(response, "Ada Lovelace")
        self.assertContains(response, "Babbage Labs")
        self.assertContains(response, "Analytical engine bio")
        self.assertContains(response, "Slack membership is on record.")

    def test_confirmed_memberships_avoids_not_in_subquery(self):
        sql = str(moderator_decisions.confirmed_memberships().query)
        self.assertIn("NOT EXISTS", sql.upper())
        self.assertNotIn("NOT (", sql.upper().split("WHERE", 1)[-1].replace("NOT EXISTS", ""))

    def test_review_query_count_is_flat_in_queue_size(self):
        Application.objects.create(user=_person("flat0"))
        self._review_queries()  # Warms per-process caches, like production workers.
        first = len(self._review_queries())
        for index in range(1, 4):
            Application.objects.create(user=_person(f"flat{index}"))
        second = len(self._review_queries())
        self.assertEqual(first, second)

    def test_review_context_reads_profiles_once(self):
        from courses.models.learner_profile import LearnerProfile

        for index in range(3):
            user = _person(f"batched{index}")
            LearnerProfile.objects.create(user=user, about_me=f"bio {index}")
            Application.objects.create(user=user)
        from community_base.kernel.services import ServiceContext

        from slack_access import management_services

        result = management_services.list_applications(
            {"after": 0, "limit": 50, "state": "pending"},
            context=ServiceContext.from_current(actor_ref=f"user:{self.reviewer.pk}"),
        )
        from slack_access import request_details

        with patch.object(
            request_details, "review_profiles", wraps=request_details.review_profiles
        ) as profiles:
            context = moderator_decisions.review_queue_context(result)
        self.assertEqual(profiles.call_count, 1)
        self.assertEqual(len(context["applications"]), 3)
        self.assertEqual(context["applications"][0]["bio"], "bio 0")


@override_settings(SLACK_WORKSPACE_ID="TSPEEDTEST1")
class CurrentMemberCostTests(TransactionTestCase):
    def test_member_check_costs_two_statements_and_memoizes(self):
        from django.utils import timezone

        user = _person("member")
        membership = Membership.objects.create(user=user, slack_user_id="USPEED01")
        RosterMember.objects.create(
            workspace_id="TSPEEDTEST1",
            slack_user_id="USPEED01",
            membership=membership,
            slack_state=RosterMember.SlackState.ACTIVE,
            baseline_validated=True,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )
        with self.assertNumQueries(1):
            self.assertEqual(current_member(user), membership)
        # The request's own repeat (the panel pre-check, then the service
        # check) costs nothing outside a transaction.
        with self.assertNumQueries(0):
            self.assertEqual(current_member(user), membership)

    def test_non_member_check_costs_one_statement(self):
        user = _person("stranger")
        with self.assertNumQueries(1):
            self.assertIsNone(current_member(user))


class SlackJoinRouteTests(TestCase):
    def test_join_post_reads_the_standby_until_it_writes(self):
        from django.conf import settings

        self.assertIn("slack", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)
        factory = RequestFactory()
        self.assertTrue(_reads_replica_until_write(factory.post("/slack?join=1")))
        self.assertTrue(_reads_replica_until_write(factory.get("/slack?join=1")))

    def test_join_post_creates_the_request_within_budget(self):
        applicant = _person("joiner")
        MonitorState.objects.get_or_create(key="graph")
        client = authenticated_studio_client(applicant)
        # The runtime-settings cache is process-wide, so what earlier tests in
        # the same process left in it would change the count.  Prime it: the
        # budget is the request's own SQL, not a settings cache refill.
        reset_runtime_settings_cache()
        runtime_setting_snapshot()
        # This TestCase includes savepoints and the database rate-limit fallback.
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(
                "/slack?join=1", {"about_me": "hello bio", "public_profile_consent": "on"}
            )
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(ctx), 15)
        self.assertTrue(Application.objects.filter(user=applicant).exists())

    def test_rate_limit_admit_does_not_pin_subsequent_reads_to_primary(self):
        from core.db_router import _mark_writes, _wrote_in_request
        from slack_access.rate_limits import admit

        applicant = _person("rl-pin")
        token = _wrote_in_request.set(False)
        try:
            with connection.execute_wrapper(_mark_writes):
                admit(applicant.pk)
            self.assertFalse(_wrote_in_request.get())
            _wrote_in_request.set(True)
            with connection.execute_wrapper(_mark_writes):
                admit(applicant.pk)
            self.assertTrue(_wrote_in_request.get())
        finally:
            _wrote_in_request.reset(token)

    def test_join_get_within_budget(self):
        applicant = _person("landing")
        client = authenticated_studio_client(applicant)
        with CaptureQueriesContext(connection) as ctx:
            response = client.get("/slack?join=1")
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 13, f"{len(ctx)} queries")
