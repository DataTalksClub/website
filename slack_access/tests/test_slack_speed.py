"""Query budgets for the Slack speed routes (intake: p95 5 s on the list GET).

``GET /studio/slack/applications/`` made ~24 statements (16 on the primary:
the staff-session touch and the list audit pin the queue context and the
render to the primary) and ``review_queue_context`` read the same profile
rows twice. ``POST /slack`` made ~20 primary statements with the membership
predicate alone costing four. These tests pin the statement counts and the
standby routing that moved the reads back off the primary.
"""

from time import monotonic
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
from core import runtime_config
from core.db_router import _reads_replica_until_write
from core.runtime_config import reset_runtime_settings_cache, runtime_setting_snapshot
from courses.models.learner_profile import LearnerProfile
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
        with patch.object(runtime_config, "_monotonic", return_value=monotonic()):
            self._review_queries()  # Warms per-process caches, like production workers.
            client = authenticated_studio_client(self.reviewer)
            # Studio reuses the authorization read in the sidebar and throttles session touches.
            with self.assertNumQueries(7):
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
        # Compare equally warm requests even if fixture setup outlasts the settings stamp TTL.
        with patch.object(runtime_config, "_monotonic", return_value=monotonic()):
            self._review_queries()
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
        self.assertIn("slack-access:join-vouch", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)
        factory = RequestFactory()
        self.assertTrue(_reads_replica_until_write(factory.get(reverse("slack-access:join-vouch"))))
        self.assertTrue(
            _reads_replica_until_write(factory.get(reverse("slack-access:join-linkedin")))
        )
        self.assertTrue(
            _reads_replica_until_write(factory.post(reverse("slack-access:join-vouch")))
        )

    def test_join_post_creates_the_request_within_budget(self):
        applicant = _person("joiner")
        MonitorState.objects.get_or_create(key="graph")
        # The vouch link waits for the community profile's bio (#670).
        LearnerProfile.objects.create(user=applicant, about_me="Data engineer")
        client = authenticated_studio_client(applicant)
        # The runtime-settings cache is process-wide, so what earlier tests in
        # the same process left in it would change the count.  Prime it: the
        # budget is the request's own SQL, not a settings cache refill.
        reset_runtime_settings_cache()
        runtime_setting_snapshot()
        # This TestCase includes savepoints and the database rate-limit fallback.
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(
                reverse("slack-access:join-vouch"),
                {
                    "public_profile_consent": "on",
                    "rules_guidelines": "on",
                    "rules_asking": "on",
                    "rules_promotion": "on",
                },
            )
        self.assertEqual(response.status_code, 302)
        # One of these is the rules-acknowledgement INSERT (three mandatory boxes).
        self.assertLessEqual(len(ctx), 20, f"{len(ctx)} queries")
        application = Application.objects.get(user=applicant)
        self.assertTrue(application.vouch_profile_consented_at is not None)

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
            response = client.get(reverse("slack-access:join-vouch"))
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 16, f"{len(ctx)} queries")


def _studio_staff(name="studio-staff"):
    from django.contrib.auth.models import Permission as Perm

    user = _person(name, staff=True)
    perms = Perm.objects.filter(
        content_type__app_label="slack_access",
        codename__in=["review_applications", "ban_members", "manage_invite_destination"],
    )
    user.user_permissions.add(*perms)
    return user


def _after_studio_auth(routed):
    """Statements inside the Studio view and render, after @capability_required."""

    # The auth bootstrap ends at the staff-session SELECT: capability_required
    # resolves the user, the permission set, then the session, before the view
    # runs. The activity touch is no longer a usable split marker -- Studio
    # navigation-cost work defers it to an end-of-request callback so the
    # render stays read-only, and the callback lands after the view's own
    # statements. Skip it here like BEGIN/COMMIT: it is request lifecycle,
    # not view work.
    seen_session_select = False
    tail: list[tuple[str, str]] = []
    for alias, sql in routed.statements:
        upper = sql.strip().upper()
        if upper in {"BEGIN", "COMMIT"} or upper.startswith(("SAVEPOINT", "RELEASE")):
            continue
        if upper.startswith('UPDATE "CORE_STAFFSESSION"'):
            continue
        if not seen_session_select:
            if upper.startswith('SELECT "CORE_STAFFSESSION"'):
                seen_session_select = True
            continue
        if any(table in sql for table in ('"cb_config_setting"', '"core_operationalsetting"')):
            continue
        tail.append((alias, sql))
    return tail


def _routed_orm_statements(routed):
    return [
        (alias, sql)
        for alias, sql in routed.statements
        if sql.strip().upper() not in {"BEGIN", "COMMIT"}
        and not sql.strip().upper().startswith(("SAVEPOINT", "RELEASE"))
        and not any(table in sql for table in ('"cb_config_setting"', '"core_operationalsetting"'))
    ]


@override_settings(SLACK_WORKSPACE_ID="TSPEEDTEST1")
class SlackStudioGetSpeedTests(TransactionTestCase):
    """Query budgets and standby routing for Studio Slack GET views (intake 8c24298d)."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        reset_runtime_settings_cache()
        runtime_setting_snapshot()
        MonitorState.objects.get_or_create(key="graph")
        self.staff = _studio_staff()

    def _get(self, url, *, params=None):
        from accounts.tests.test_signin_phases import routed_statements

        client = authenticated_studio_client(self.staff)
        client.get(url, data=params or {})  # Warm process caches like production workers.
        client.cookies.pop("_dtc_rw", None)
        with (
            patch("core.db_router.primary_wal_lsn", return_value="16/B374D848"),
            patch("core.db_router.replica_has_replayed", return_value=True),
            routed_statements() as routed,
        ):
            response = client.get(url, data=params or {})
        return response, routed

    def test_review_get_rides_standby_after_list_audit(self):
        """GET /studio/slack/applications/ renders from the standby (intake f253fea3).

        The list audit writes one AuditEvent row that nothing below reads
        back. The render must ride the standby anyway instead of waiting for
        the standby to replay the fresh audit LSN (which with healthy lag
        almost always reports unreplayed and pins the render to the remote
        primary over WireGuard). The replay mock answers False here -- the
        production steady state right after the audit commit -- so the old
        caught-up render would stay on the primary while the fixed render
        stays on the standby.
        """

        from accounts.tests.test_signin_phases import routed_statements

        applicant = _person("review-standby")
        Application.objects.create(user=applicant)
        client = authenticated_studio_client(self.staff)
        client.get(reverse("studio:slack-review"))  # Warm process caches.
        client.cookies.pop("_dtc_rw", None)
        with (
            patch("core.db_router.primary_wal_lsn", return_value="16/B374D848"),
            patch("core.db_router.replica_has_replayed", return_value=False),
            routed_statements() as routed,
        ):
            response = client.get(reverse("studio:slack-review"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Applicant #{applicant.pk}")
        all_statements = _routed_orm_statements(routed)
        post_auth = _after_studio_auth(routed)
        primary = [sql for alias, sql in all_statements if alias == "primary"]
        primary_reads = [sql for sql in primary if sql.lstrip().upper().startswith("SELECT")]
        self.assertLessEqual(len(post_auth), 4, routed.describe())
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertEqual(primary_reads, [], routed.describe())

    def test_joins_report_get_rides_standby_within_query_and_dbp_budget(self):
        from django.utils import timezone

        from slack_access.models import JoinObservation

        now = timezone.now()
        MonitorState.objects.update_or_create(
            key="slack-joins",
            defaults={"baseline_at": now, "last_success_at": now},
        )
        sponsor = Membership.objects.create(user=_person("j-sponsor"), slack_user_id="UJS0001")
        JoinObservation.objects.create(slack_user_id="UJHIST01", classification="historical")
        first_app = Application.objects.create(user=_person("j-app0"), sponsor=sponsor)
        JoinObservation.objects.create(
            slack_user_id="UJOBS000",
            inviter_slack_id="UJINV000",
            classification="website_approved",
            application=first_app,
            joined_at=now,
        )

        url = reverse("studio:slack-report")
        first_response, first_routed = self._get(url)
        self.assertEqual(first_response.status_code, 200)

        for idx in range(1, 5):
            app = Application.objects.create(user=_person(f"j-app{idx}"), sponsor=sponsor)
            JoinObservation.objects.create(
                slack_user_id=f"UJOBS{idx:03d}",
                inviter_slack_id=f"UJINV{idx:03d}",
                classification="outside_flow" if idx % 2 else "unknown",
                application=app if idx % 2 else None,
                joined_at=now,
            )

        response, routed = self._get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "UJOBS000")
        self.assertContains(response, "UJINV000")
        self.assertContains(response, str(sponsor.public_id))
        self.assertContains(response, "Last successful poll:")
        self.assertNotContains(response, "UJHIST01")

        all_statements = _routed_orm_statements(routed)
        post_auth = _after_studio_auth(routed)
        primary = [sql for alias, sql in all_statements if alias == "primary"]
        primary_reads = [sql for sql in primary if sql.lstrip().upper().startswith("SELECT")]

        # Flat in observation count: 1 standby report+monitor read, 1 audit, 1 standby nav read.
        self.assertEqual(len(all_statements), len(_routed_orm_statements(first_routed)))
        self.assertLessEqual(len(post_auth), 3, routed.describe())
        self.assertLessEqual(len(all_statements), 10, routed.describe())
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertEqual(primary_reads, [], routed.describe())

    def test_joins_report_empty_observations_reads_monitor_on_standby(self):
        from django.utils import timezone

        from slack_access.models import JoinObservation

        now = timezone.now()
        MonitorState.objects.update_or_create(
            key="slack-joins",
            defaults={"baseline_at": now, "last_success_at": now},
        )
        JoinObservation.objects.create(slack_user_id="UJHIST99", classification="historical")

        response, routed = self._get(reverse("studio:slack-report"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Last successful poll:")
        self.assertContains(response, "No joins after the baseline have been recorded.")

        all_statements = _routed_orm_statements(routed)
        post_auth = _after_studio_auth(routed)
        primary = [sql for alias, sql in all_statements if alias == "primary"]
        self.assertLessEqual(len(post_auth), 4, routed.describe())
        self.assertLessEqual(len(primary), 2, routed.describe())

    def test_member_joins_callback_report_coalesces_counts_and_rides_standby(self):
        from django.utils import timezone

        from slack_access.models import MemberJoinEvent

        now = timezone.now()
        outcomes = [
            "",
            MemberJoinEvent.Outcome.LEGITIMATE,
            MemberJoinEvent.Outcome.BYPASS,
            MemberJoinEvent.Outcome.UNKNOWN,
        ]
        for idx, outcome in enumerate(outcomes):
            MemberJoinEvent.objects.create(
                workspace_id="TSPEEDTEST1",
                slack_user_id=f"UMJE{idx:04d}",
                event_id=f"EvSpeed{idx:04d}",
                event_time=now,
                classification=(
                    MemberJoinEvent.Classification.OUTSIDE_FLOW
                    if idx % 2
                    else MemberJoinEvent.Classification.WEBSITE_APPROVED
                ),
                reason="unapproved_join" if idx % 2 else "approved_application",
                intended_action=(
                    MemberJoinEvent.IntendedAction.MODERATOR_BAN
                    if idx % 2
                    else MemberJoinEvent.IntendedAction.NONE
                ),
                outcome=outcome,
            )

        response, routed = self._get(reverse("studio:slack-member-joins"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "UMJE0000")

        all_statements = _routed_orm_statements(routed)
        post_auth = _after_studio_auth(routed)
        primary = [sql for alias, sql in all_statements if alias == "primary"]
        primary_reads = [sql for sql in primary if sql.lstrip().upper().startswith("SELECT")]

        # 1 rows read + 1 coalesced GROUP BY summary + 1 audit write + 1 standby nav read = 4.
        self.assertLessEqual(len(post_auth), 4, routed.describe())
        self.assertLessEqual(len(primary), 2, routed.describe())
        self.assertEqual(primary_reads, [], routed.describe())

    def test_destination_and_moderation_gets_ride_standby(self):
        from django.utils import timezone

        from slack_access import services
        from slack_access.models import InvitationEdge

        services.rotate_destination(
            self.staff, "https://join.slack.com/t/synthetic/shared_invite/zt-speed"
        )
        dest_response, dest_routed = self._get(reverse("studio:slack-destination"))
        self.assertEqual(dest_response.status_code, 200)
        self.assertContains(dest_response, "Configured in Studio")
        dest_all = _routed_orm_statements(dest_routed)
        dest_primary = [sql for alias, sql in dest_all if alias == "primary"]
        self.assertLessEqual(len(_after_studio_auth(dest_routed)), 3, dest_routed.describe())
        self.assertLessEqual(len(dest_primary), 2, dest_routed.describe())
        self.assertEqual(
            [sql for sql in dest_primary if sql.lstrip().upper().startswith("SELECT")],
            [],
            dest_routed.describe(),
        )

        # Empty moderation form: 0 service queries, render rides standby (1 staffsession touch).
        mod_response, mod_routed = self._get(reverse("studio:slack-moderation"))
        self.assertEqual(mod_response.status_code, 200)
        mod_all = _routed_orm_statements(mod_routed)
        mod_primary = [sql for alias, sql in mod_all if alias == "primary"]
        self.assertLessEqual(len(mod_primary), 1, mod_routed.describe())

        # Branch preview with slack_user_id: render after atomic preview rides standby,
        # and branch member rows are fetched once (not re-queried by _decorate).
        root_member = Membership.objects.create(user=_person("m-root"), slack_user_id="UMROOT01")
        child_member = Membership.objects.create(user=_person("m-child"), slack_user_id="UMCHLD01")
        for member in (root_member, child_member):
            RosterMember.objects.create(
                workspace_id="TSPEEDTEST1",
                slack_user_id=member.slack_user_id,
                membership=member,
                slack_state=RosterMember.SlackState.ACTIVE,
                baseline_validated=True,
                state_source="roster",
                state_recorded_at=timezone.now(),
            )
        InvitationEdge.objects.create(
            voucher=root_member,
            invitee=child_member,
            source="vouch",
        )
        prev_response, prev_routed = self._get(
            reverse("studio:slack-moderation"), params={"slack_user_id": "UMCHLD01"}
        )
        self.assertEqual(prev_response.status_code, 200)
        self.assertContains(prev_response, "UMROOT01")
        prev_statements = _routed_orm_statements(prev_routed)
        permission_reads = [alias for alias, sql in prev_statements if '"auth_permission"' in sql]
        self.assertEqual(permission_reads, ["standby"], prev_routed.describe())
        self.assertFalse(
            any('"auth_permission"' in sql for _, sql in _after_studio_auth(prev_routed)),
            prev_routed.describe(),
        )

    def test_appeals_and_reconciliation_gets_avoid_n_plus_one_and_ride_standby(self):
        from django.utils import timezone

        from courses.models.learner_profile import LearnerProfile
        from slack_access import request_details
        from slack_access.models import JoinFlowAppeal, MemberJoinEvent, Suspension

        now = timezone.now()
        for idx in range(3):
            user = _person(f"ap-user{idx}")
            LearnerProfile.objects.create(
                user=user,
                about_me=f"Appeal bio {idx}",
                company_name=f"Company {idx}",
            )
            app = Application.objects.create(
                user=user,
                state=Application.State.BANNED,
                suspension=Suspension.JOIN_FLOW,
            )
            join = MemberJoinEvent.objects.create(
                workspace_id="TSPEEDTEST1",
                slack_user_id=f"UAPP{idx:04d}",
                event_id=f"EvAppeal{idx:04d}",
                event_time=now,
                classification=MemberJoinEvent.Classification.OUTSIDE_FLOW,
                reason="unapproved_join",
                intended_action=MemberJoinEvent.IntendedAction.MODERATOR_BAN,
                matched_user=user,
                application=app,
            )
            JoinFlowAppeal.objects.create(join=join, application=app)

        with patch.object(
            request_details, "review_profiles", wraps=request_details.review_profiles
        ) as profiles_spy:
            ap_response, ap_routed = self._get(reverse("studio:slack-appeals"))
        self.assertEqual(ap_response.status_code, 200)
        self.assertEqual(profiles_spy.call_count, 0)
        self.assertContains(ap_response, "Appeal bio 0")
        ap_all = _routed_orm_statements(ap_routed)
        ap_primary = [sql for alias, sql in ap_all if alias == "primary"]
        self.assertLessEqual(len(_after_studio_auth(ap_routed)), 3, ap_routed.describe())
        self.assertLessEqual(len(ap_primary), 2, ap_routed.describe())

        # Reconciliation preview: flat in eligible candidates (no N+1 _verified per row).
        for idx in range(4):
            cand = _person(f"rec-user{idx}")
            Application.objects.create(user=cand, state=Application.State.PENDING)
            mem = Membership.objects.create(user=cand, slack_user_id=f"UREC{idx:04d}", present=True)
            RosterMember.objects.create(
                workspace_id="TSPEEDTEST1",
                slack_user_id=mem.slack_user_id,
                membership=mem,
                slack_state=RosterMember.SlackState.ACTIVE,
                baseline_validated=True,
                state_source="roster",
                state_recorded_at=now,
            )
        rec_response, rec_routed = self._get(reverse("studio:slack-reconciliation"))
        self.assertEqual(rec_response.status_code, 200)
        self.assertContains(rec_response, "UREC0000")
        rec_all = _routed_orm_statements(rec_routed)
        rec_primary = [sql for alias, sql in rec_all if alias == "primary"]
        self.assertLessEqual(len(_after_studio_auth(rec_routed)), 7, rec_routed.describe())
        self.assertLessEqual(len(rec_primary), 2, rec_routed.describe())
        self.assertEqual(
            [sql for sql in rec_primary if sql.lstrip().upper().startswith("SELECT")],
            [],
            rec_routed.describe(),
        )
