"""Studio: one campaign's invitation program (``studio_courses/views/campaign_referrals.py``).

The page is behind the course-operator right, and every decision made on it
reaches the database only through ``courses.referrals``, which writes an audit
event for each one.
"""

from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent
from courses import referrals
from courses.models import (
    CourseRegistration,
    ReferralAttribution,
    ReferralLink,
    ReferralProgram,
    RegistrationCampaign,
)
from courses.tests.referral_support import create_member
from studio_courses.tests.campaign_view_base import (
    CampaignStudioCoursesViewBase,
    admin_credentials,
    credentials,
)

ALIAS = ReferralLink.AliasStatus


class CampaignReferralsAccessTests(CampaignStudioCoursesViewBase):
    def setUp(self):
        super().setUp()
        self.campaign = self.create_llm_registration_campaign()
        self.url = reverse(
            "studio_courses_campaign_referrals", kwargs={"campaign_slug": self.campaign.slug}
        )

    def test_an_anonymous_visitor_is_sent_to_sign_in(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_a_member_without_the_course_operator_right_is_kept_out(self):
        self.client.login(**credentials)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_an_operator_sees_a_campaign_with_no_program(self):
        self.client.login(**admin_credentials)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "LLM Zoomcamp invitations")
        self.assertContains(response, "Invitations are off")
        self.assertContains(response, "has no invitation program yet")
        self.assertIsNone(referrals.program_for_campaign(self.campaign))


class CampaignReferralsOperatorTests(CampaignStudioCoursesViewBase):
    def setUp(self):
        super().setUp()
        self.campaign = self.create_llm_registration_campaign()
        self.url = reverse(
            "studio_courses_campaign_referrals", kwargs={"campaign_slug": self.campaign.slug}
        )
        self.program = ReferralProgram.objects.create(campaign=self.campaign, is_enabled=True)
        self.client.login(**admin_credentials)

    def member_with_link(self, username, *, alias=None, status=None):
        _, registration = create_member(username, f"{username}@example.com", campaign=self.campaign)
        link = referrals.link_for_registration(registration, self.program)
        assert link is not None
        if alias:
            referrals.submit_alias(link, alias)
            if status and status != ALIAS.PENDING:
                referrals.decide_alias(link, status, actor_ref="user:1")
        return link

    def post(self, action, **fields):
        return self.client.post(self.url, {"referral_action": action, **fields})

    def audit_actions(self):
        return set(
            AuditEvent.objects.filter(
                target_type__in=["courses.referral_program", "courses.referral_link"]
            ).values_list("action", flat=True)
        )

    def test_the_page_lists_members_with_their_counts(self):
        self.member_with_link("ada", alias="Ada", status=ALIAS.APPROVED)
        self.member_with_link("bo")
        self.member_with_link("cy", alias="Cy")

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invitations are on")
        self.assertContains(response, "Ada")
        self.assertContains(response, "Name approved")
        self.assertContains(response, "Cy")
        self.assertContains(response, "Name awaiting review")
        self.assertContains(response, "No name requested")
        aggregates = response.context["aggregates"]
        self.assertEqual((aggregates.links, aggregates.aliases_pending), (3, 1))
        self.assertNotContains(response, "ada@example.com")

    def test_turning_invitations_on_creates_the_program_and_an_audit_event(self):
        self.program.delete()

        response = self.post("settings", is_enabled="on")

        self.assertRedirects(response, self.url)
        program = ReferralProgram.objects.get(campaign=self.campaign)
        self.assertTrue(program.is_enabled)
        self.assertFalse(program.leaderboard_published)
        self.assertIn("courses.referral_program.created", self.audit_actions())

    def test_a_program_stays_off_until_it_is_turned_on(self):
        self.program.delete()

        self.post("settings")

        program = ReferralProgram.objects.get(campaign=self.campaign)
        self.assertFalse(program.is_enabled)

    def test_the_leaderboard_cannot_be_published_while_invitations_are_off(self):
        response = self.post("settings", leaderboard_published="on")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Turn invitations on before publishing")
        self.program.refresh_from_db()
        self.assertFalse(self.program.leaderboard_published)

    def test_publishing_the_leaderboard_is_an_audited_change(self):
        self.post("settings", is_enabled="on", leaderboard_published="on")

        self.program.refresh_from_db()
        self.assertTrue(self.program.leaderboard_published)
        event = AuditEvent.objects.get(action="courses.referral_program.updated")
        self.assertEqual(
            event.changes["leaderboard_published"],
            {"before": False, "after": True},
        )

    def test_a_leaderboard_name_is_approved_with_an_audit_event(self):
        link = self.member_with_link("ada", alias="Ada")

        response = self.post("approve_alias", link_id=link.pk)

        self.assertRedirects(response, self.url)
        link.refresh_from_db()
        self.assertEqual(link.alias_status, ALIAS.APPROVED)
        self.assertIsNotNone(link.alias_decided_at)
        event = AuditEvent.objects.get(action="courses.referral_link.alias_decided")
        self.assertEqual(event.changes["alias_status"], {"before": "pending", "after": "approved"})
        self.assertNotIn("Ada", str(event.changes))

    def test_a_leaderboard_name_is_rejected(self):
        link = self.member_with_link("ada", alias="Ada")

        self.post("reject_alias", link_id=link.pk)

        link.refresh_from_db()
        self.assertEqual(link.alias_status, ALIAS.REJECTED)

    def test_a_member_who_asked_for_nothing_cannot_be_decided_about(self):
        link = self.member_with_link("bo")

        response = self.post("approve_alias", link_id=link.pk)

        self.assertRedirects(response, self.url)
        link.refresh_from_db()
        self.assertEqual(link.alias_status, "")

    def test_excluding_and_restoring_a_member(self):
        link = self.member_with_link("ada", alias="Ada", status=ALIAS.APPROVED)

        self.post("exclude", link_id=link.pk)
        link.refresh_from_db()
        self.assertIsNotNone(link.excluded_at)
        self.assertIsNone(referrals.resolve_invite(link.token))

        self.post("restore", link_id=link.pk)

        link.refresh_from_db()
        self.assertIsNone(link.excluded_at)
        self.assertIsNotNone(referrals.resolve_invite(link.token))
        events = AuditEvent.objects.filter(action="courses.referral_link.exclusion_changed")
        self.assertEqual(
            sorted(event.changes["excluded"]["after"] for event in events),
            [False, True],
        )

    def test_another_campaigns_member_cannot_be_changed_from_here(self):
        other = RegistrationCampaign.objects.create(
            slug="elsewhere", title="Elsewhere", current_course=self.course
        )
        other_program = ReferralProgram.objects.create(campaign=other, is_enabled=True)
        _, registration = create_member("elsewhere", "elsewhere@example.com", campaign=other)
        link = referrals.link_for_registration(registration, other_program)
        assert link is not None

        response = self.post("exclude", link_id=link.pk)

        self.assertEqual(response.status_code, 404)
        link.refresh_from_db()
        self.assertIsNone(link.excluded_at)

    def test_an_unknown_action_changes_nothing(self):
        link = self.member_with_link("ada", alias="Ada")

        response = self.post("mystery", link_id=link.pk)

        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        follow_up = self.client.get(self.url)
        self.assertContains(follow_up, "Unknown invitation action.")
        link.refresh_from_db()
        self.assertEqual(link.alias_status, ALIAS.PENDING)

    def test_member_actions_need_a_program(self):
        self.program.delete()

        response = self.post("exclude", link_id=1)

        self.assertRedirects(response, self.url)

    def test_the_member_filters(self):
        self.member_with_link("ada", alias="Marlow", status=ALIAS.APPROVED)
        self.member_with_link("bo", alias="Quillon")
        excluded = self.member_with_link("cy", alias="Thorne", status=ALIAS.APPROVED)
        referrals.set_link_excluded(excluded, True, actor_ref="user:1")

        response = self.client.get(self.url, {"show": "pending"})

        self.assertContains(response, "Quillon")
        self.assertNotContains(response, "Marlow")
        self.assertNotContains(response, "Thorne")

        response = self.client.get(self.url, {"show": "excluded"})
        self.assertContains(response, "Thorne")
        self.assertNotContains(response, "Marlow")
        self.assertNotContains(response, "Quillon")

    def test_an_unknown_filter_falls_back_to_everyone(self):
        self.member_with_link("ada", alias="Ada")

        response = self.client.get(self.url, {"show": "nonsense"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ada")

    def test_the_aggregates_count_the_program(self):
        link = self.member_with_link("ada", alias="Ada")
        other_link = self.member_with_link("bo", alias="Bo", status=ALIAS.REJECTED)
        referrals.set_link_excluded(other_link, True, actor_ref="user:1")
        for index, (owner, credited) in enumerate(
            [(link, True), (link, True), (link, False), (other_link, True)]
        ):
            invitee = CourseRegistration.objects.create(
                campaign=self.campaign,
                email=f"guest{index}@example.com",
                name="Guest",
                country="Canada",
                region="North America",
                role=CourseRegistration.Role.DATA_ENGINEER,
            )
            ReferralAttribution.objects.create(
                link=owner,
                registration=invitee,
                credited_at=timezone.now() if credited else None,
            )

        response = self.client.get(self.url)

        aggregates = referrals.program_aggregates(self.program)
        self.assertEqual(
            (aggregates.links, aggregates.excluded, aggregates.attributed, aggregates.confirmed),
            (2, 1, 4, 3),
        )
        self.assertEqual(response.context["aggregates"].confirmed, 3)
        self.assertNotContains(response, "guest0@example.com")
