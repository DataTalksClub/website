"""Existing Slack members see workspace access, not a request (intake 2955fb98).

Synthetic accounts only. The predicate mirrors the reconciliation eligibility
check (intake 10858875); these tests pin it so the two stay in step.
"""

from typing import Any

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from onboarding.models import PendingIntent
from slack_access import services
from slack_access.existing_member import WORKSPACE_URL, current_member
from slack_access.models import (
    Application,
    Decision,
    LinkedInEvidence,
    MemberJoinEvent,
    Membership,
    RosterMember,
    Suspension,
)

User = get_user_model()
WORKSPACE = "TSYNTHETIC1"


def _person(name, *, verified=True):
    user = User.objects.create_user(
        username=f"existing-{name}", email=f"dev+existing-{name}@dtcdev.click"
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
    return user


def _roster_member(user, slack_id, *, state="active", baseline=True, workspace=WORKSPACE, **extra):
    membership = Membership.objects.create(user=user, slack_user_id=slack_id, **extra)
    RosterMember.objects.create(
        workspace_id=workspace,
        slack_user_id=slack_id,
        membership=membership,
        slack_state=state,
        baseline_validated=baseline,
        state_source="roster",
        state_recorded_at=timezone.now(),
    )
    return membership


def _join(slack_id, **fields):
    defaults = {
        "event_id": f"evt-{slack_id}-{MemberJoinEvent.objects.count()}",
        "workspace_id": WORKSPACE,
        "slack_user_id": slack_id,
        "event_time": timezone.now(),
        "classification": "historical",
        "reason": "synthetic",
        "intended_action": "none",
        "enforcement": "not_requested",
    }
    defaults.update(fields)
    return MemberJoinEvent.objects.create(**defaults)


def _snapshot():
    """Everything an already-member page must never write."""

    return (
        Application.objects.count(),
        Decision.objects.count(),
        LinkedInEvidence.objects.count(),
        EmailDelivery.objects.count(),
        PendingIntent.objects.count(),
        list(Membership.objects.values_list("pk", "user_id", "present", "banned_at", "suspension")),
        list(RosterMember.objects.values_list("pk", "slack_state", "baseline_validated")),
    )


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class CurrentMemberPredicateTests(TestCase):
    def test_linked_active_baseline_member_is_current(self):
        user = _person("active")
        membership = _roster_member(user, "UACTIVE1")
        self.assertEqual(current_member(user), membership)

    def test_every_untrusted_case_is_not_a_member(self):
        cases: dict[str, dict[str, Any]] = {
            "deactivated": {"state": "deactivated"},
            "not-baseline": {"baseline": False},
            "other-workspace": {"workspace": "TOTHER0001"},
            "banned": {"banned_at": timezone.now()},
            "suspended": {"suspension": Suspension.JOIN_FLOW},
            "absent": {"present": False},
        }
        for index, (name, options) in enumerate(cases.items()):
            with self.subTest(name):
                user = _person(name)
                _roster_member(user, f"UCASE{index:04d}", **options)
                self.assertIsNone(current_member(user))

    def test_unverified_or_inactive_account_is_not_a_member(self):
        unverified = _person("unverified", verified=False)
        _roster_member(unverified, "UUNVER01")
        self.assertIsNone(current_member(unverified))
        inactive = _person("inactive")
        _roster_member(inactive, "UINACT01")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        self.assertIsNone(current_member(inactive))

    def test_unlinked_roster_row_is_never_inferred(self):
        # Same address, but the roster import never bound the membership
        # (no unique verified match): no inference from email or name.
        user = _person("unlinked")
        Membership.objects.create(user=None, slack_user_id="UUNLINK1")
        self.assertIsNone(current_member(user))

    def test_conflicting_join_identity_is_not_a_member(self):
        user = _person("ambiguous")
        _roster_member(user, "UAMBIG01")
        _join("UAMBIG01", identity_ambiguous=True)
        self.assertIsNone(current_member(user))
        other = _person("other")
        user2 = _person("matched-other")
        _roster_member(user2, "UOTHER01")
        _join("UOTHER01", matched_user=other)
        self.assertIsNone(current_member(user2))
        # A join matched to the same account is fine.
        user3 = _person("matched-self")
        membership = _roster_member(user3, "USELF001")
        _join("USELF001", matched_user=user3)
        self.assertEqual(current_member(user3), membership)

    @override_settings(SLACK_WORKSPACE_ID="")
    def test_no_configured_workspace_means_no_member(self):
        user = _person("unconfigured")
        _roster_member(user, "UNOCONF1")
        self.assertIsNone(current_member(user))

    def test_anonymous_is_not_a_member(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertIsNone(current_member(AnonymousUser()))
        self.assertIsNone(current_member(None))


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class AlreadyMemberEntryPointTests(TestCase):
    def setUp(self):
        self.user = _person("member")
        self.membership = _roster_member(self.user, "UMEMBER1")
        self.client.force_login(self.user)

    def assert_already_member_page(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already in Slack")
        self.assertContains(response, f'href="{WORKSPACE_URL}"')
        self.assertContains(response, "Open Slack", count=1)
        self.assertContains(response, f'href="{reverse("account_settings")}">Edit your profile</a>')
        self.assertContains(
            response, f'href="{reverse("slack-access:invite")}">Invite someone you know</a>'
        )
        self.assertNotContains(response, "Short bio")
        self.assertNotContains(response, "Request access")
        self.assertIn("no-store", response["Cache-Control"])

    def test_slack_entry_shows_workspace_access_without_writes(self):
        before = _snapshot()
        response = self.client.get("/community/slack/")
        self.assert_already_member_page(response)
        self.assertEqual(_snapshot(), before)

    def test_join_section_shows_workspace_access_and_refuses_a_post(self):
        before = _snapshot()
        # The retired Join Slack state sends a current member to the chooser,
        # which hands straight to workspace access; a POST writes nothing.
        response = self.client.get("/slack?join=1")
        if response.status_code == 404:
            self.skipTest("The Slack landing record is not seeded in this database.")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/community/slack/join/")
        # The chooser hands a current member straight to workspace access.
        self.assert_already_member_page(self.client.get("/slack?join=1", follow=True))
        response = self.client.post("/slack?join=1", {"about_me": "Synthetic bio"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/community/slack/join/")
        self.assertEqual(_snapshot(), before)

    def test_direct_request_post_creates_nothing(self):
        before = _snapshot()
        response = self.client.post("/community/slack/", {"about_me": "Synthetic bio"})
        self.assert_already_member_page(response)
        self.assertEqual(_snapshot(), before)

    def test_service_refuses_a_request_for_a_current_member(self):
        before = _snapshot()
        with self.assertRaises(services.AlreadyInSlack):
            services.apply(self.user)
        self.assertEqual(_snapshot(), before)

    def test_confirmed_intent_for_a_member_opens_no_request(self):
        # An intent started before the member was recognised (any start path)
        # completes into workspace access: no request, no follow-up email.
        from onboarding import services as onboarding_services

        intent = onboarding_services.start_intent(
            action="slack",
            email=self.user.email,
            answers={"about_me": "Typed before recognition"},
        ).intent
        onboarding_services.complete_intent(intent, proven=True)
        intent.refresh_from_db()
        self.assertFalse(Application.objects.filter(user=self.user).exists())
        self.assertEqual(intent.result_message, "You are already a member of DataTalks.Club Slack.")
        self.assertFalse(
            EmailDelivery.objects.filter(purpose=onboarding_services.FOLLOWUP_PURPOSE).exists()
        )

    def test_pending_request_of_a_member_is_kept_and_access_shown(self):
        Membership.objects.filter(pk=self.membership.pk).update(user=None)
        application = services.apply(self.user)
        Membership.objects.filter(pk=self.membership.pk).update(user=self.user)
        before = _snapshot()
        response = self.client.get("/community/slack/")
        self.assert_already_member_page(response)
        self.assertEqual(_snapshot(), before)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)

    def test_declined_request_keeps_its_own_page(self):
        Membership.objects.filter(pk=self.membership.pk).update(user=None)
        application = services.apply(self.user)
        Application.objects.filter(pk=application.pk).update(state=Application.State.REJECTED)
        Membership.objects.filter(pk=self.membership.pk).update(user=self.user)
        response = self.client.get("/community/slack/")
        self.assertContains(response, "Your application was declined.")
        self.assertNotContains(response, "Open Slack")

    def test_banned_member_never_sees_workspace_access(self):
        Membership.objects.filter(pk=self.membership.pk).update(
            banned_at=timezone.now(), suspension=Suspension.ABUSE
        )
        response = self.client.get("/community/slack/")
        self.assertNotContains(response, "Open Slack", status_code=response.status_code)
        with self.assertRaises(PermissionDenied):
            services.apply(self.user)
