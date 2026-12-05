"""The invitation pages: a member's own link, and the campaign's leaderboard.

What these hold up (``_docs/runbooks/referrals.md``):

* the page has one primary action, and it follows the visitor: copy the link
  for a member who may invite, register for everyone else;
* a member sees how many invites they have and never who the invitees are;
* the leaderboard shows reviewed names only, never contacts, and only to the
  extent the operator published it;
* nothing of this exists for a campaign whose program is off.
"""

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from courses import referrals
from courses.models import CourseRegistration, ReferralAttribution, ReferralLink
from courses.tests.referral_support import ReferralCampaignCase, create_member

ALIAS = ReferralLink.AliasStatus
STATUS = CourseRegistration.Status
MAIN_START = b'<main id="main-content"'
MAIN_END = b"</main>"


def main_of(response):
    """The response body inside the page's main landmark: the shell's own
    buttons (the masthead's sign-up pill, the closing stripes) are not this
    page's call to action and are left out of the count."""

    content = response.content
    return content[content.index(MAIN_START) : content.rindex(MAIN_END)]


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class DashboardPageTests(ReferralCampaignCase):
    def setUp(self):
        super().setUp()
        _, self.inviter = self.member("inviter")
        self.link = self.link_for(self.inviter)

    def open(self, user=None):
        if user is not None:
            self.client.force_login(user)
        return self.client.get(self.dashboard_url())

    def test_a_member_with_a_link_gets_exactly_one_primary_action(self):
        response = self.open(self.inviter.user)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invite friends")
        self.assertContains(response, f"http://testserver/courses/invite/{self.link.token}/")
        self.assertContains(response, "Copy invite link")
        self.assertContains(response, "data-referral-link-card")
        main = main_of(response)
        self.assertEqual(main.count(b"cta-primary"), 1)
        # The control never takes a click before its script is ready.
        self.assertIn(b"data-copy-invite-link", main)
        self.assertIn(b"disabled", main)

    def test_the_page_is_private_and_not_indexed(self):
        response = self.open(self.inviter.user)

        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(response, '<meta name="robots" content="noindex">')

    def test_counts_are_shown_and_never_an_invitee(self):
        self.invited("first@example.com", credited=True)
        self.invited("second@example.com", credited=False)

        response = self.open(self.inviter.user)

        self.assertContains(response, b"<strong>1</strong> confirmed invite")
        self.assertContains(response, "1 waiting for confirmation")
        self.assertNotContains(response, "first@example.com")
        self.assertNotContains(response, "second@example.com")
        self.assertNotContains(response, "First")
        self.assertNotContains(response, "Second")

    def invited(self, email, *, credited):
        user, registration = create_member(email.split("@")[0], email, campaign=self.campaign)
        return ReferralAttribution.objects.create(
            link=self.link,
            registration=registration,
            credited_at=timezone.now() if credited else None,
        )

    def test_an_anonymous_visitor_without_a_leaderboard_is_sent_to_sign_in(self):
        response = self.open()

        login_url = reverse("login")
        self.assertRedirects(
            response,
            f"{login_url}?next={self.dashboard_url()}",
            fetch_redirect_response=False,
        )

    def test_an_anonymous_visitor_with_a_leaderboard_sees_it_and_a_way_in(self):
        self.program.leaderboard_published = True
        self.program.save(update_fields=["leaderboard_published"])
        self.approved_member("Ada", invites=2)

        response = self.open()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Get your own link")
        self.assertContains(response, f'href="{self.campaign_url()}"')
        self.assertContains(response, "Ada")
        self.assertContains(response, b"<strong>2</strong> confirmed invites")
        main = main_of(response)
        self.assertEqual(main.count(b"cta-primary"), 1)
        self.assertNotIn(self.link.token.encode(), main)
        self.assertNotIn(b"referral-name-heading", main)

    def approved_member(self, alias, *, invites, excluded=False):
        _, registration = self.member(alias.lower(), f"{alias.lower()}@example.com")
        link = self.link_for(registration)
        referrals.submit_alias(link, alias)
        referrals.decide_alias(link, ALIAS.APPROVED, actor_ref="user:1")
        for index in range(invites):
            _, invitee = create_member(
                f"{alias.lower()}-{index}",
                f"{alias.lower()}-{index}@example.com",
                campaign=self.campaign,
            )
            ReferralAttribution.objects.create(
                link=link, registration=invitee, credited_at=timezone.now()
            )
        if excluded:
            referrals.set_link_excluded(link, True, actor_ref="user:1")
        return link

    def test_a_member_without_a_registration_is_offered_the_registration(self):
        response = self.open(self.visitor("new"))

        self.assertContains(response, "Get your own link")
        self.assertContains(response, f'href="{self.campaign_url()}"')
        self.assertNotIn(self.link.token.encode(), response.content)

    def test_an_unconfirmed_registration_is_asked_to_finish_it(self):
        _, member = self.member("later", confirmed=False)

        response = self.open(member.user)

        self.assertContains(response, "Confirm your email to get your link")
        self.assertContains(response, f'href="{self.campaign_url()}#registration-form-heading"')
        self.assertNotIn(b"/courses/invite/", main_of(response))

    def test_a_pending_application_is_told_it_is_under_review(self):
        _, member = self.member("applicant", status=STATUS.PENDING)

        response = self.open(member.user)

        self.assertContains(response, "Your application is being reviewed")
        self.assertEqual(main_of(response).count(b"cta-primary"), 0)

    def test_a_rejected_application_gets_no_link(self):
        _, member = self.member("refused", status=STATUS.REJECTED)

        response = self.open(member.user)

        self.assertContains(response, "Your application was not accepted")
        self.assertNotIn(b"/courses/invite/", response.content)

    def test_an_excluded_member_is_offered_no_link(self):
        referrals.set_link_excluded(self.link, True, actor_ref="user:1")

        response = self.open(self.inviter.user)

        self.assertContains(response, "Your invite link is not active")
        self.assertNotIn(self.link.token.encode(), response.content)
        self.assertEqual(main_of(response).count(b"cta-primary"), 0)

    def test_an_unpublished_leaderboard_is_hidden_from_everyone(self):
        self.approved_member("Ada", invites=2)

        response = self.open(self.inviter.user)

        self.assertNotContains(response, "Leaderboard")
        self.assertNotContains(response, "Ada")

    def test_the_trail_stops_at_the_course(self):
        course_page = reverse("course_family", kwargs={"course_slug": self.course.course.slug})

        response = self.open(self.inviter.user)

        self.assertContains(response, f'href="{course_page}"')
        # The heading already says "Invite friends": the trail does not repeat it.
        self.assertNotContains(response, "Invite friends</a>")

    def test_a_campaign_without_a_cohort_carries_the_hub_alone(self):
        from courses.models import RegistrationCampaign

        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(current_course=None)

        response = self.open(self.inviter.user)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.campaign.title)


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class LeaderboardTests(ReferralCampaignCase):
    def setUp(self):
        super().setUp()
        self.program.leaderboard_published = True
        self.program.save(update_fields=["leaderboard_published"])
        _, self.inviter = self.member("inviter")
        self.link = self.link_for(self.inviter)

    def member_with_name(self, alias, *, invites, status=ALIAS.APPROVED, excluded=False):
        _, registration = self.member(alias.lower(), f"{alias.lower()}@example.com")
        link = self.link_for(registration)
        referrals.submit_alias(link, alias)
        if status != ALIAS.PENDING:
            referrals.decide_alias(link, status, actor_ref="user:1")
        for index in range(invites):
            _, invitee = create_member(
                f"{alias.lower()}{index}",
                f"{alias.lower()}{index}@example.com",
                campaign=self.campaign,
            )
            ReferralAttribution.objects.create(
                link=link, registration=invitee, credited_at=timezone.now()
            )
        if excluded:
            referrals.set_link_excluded(link, True, actor_ref="user:1")
        return link

    def test_only_reviewed_names_with_a_confirmed_invite_are_listed(self):
        self.member_with_name("Ada", invites=3)
        self.member_with_name("Bo", invites=2)
        self.member_with_name("Cy", invites=1, status=ALIAS.PENDING)
        self.member_with_name("Di", invites=1, status=ALIAS.REJECTED)
        self.member_with_name("Ed", invites=2, excluded=True)
        self.member_with_name("Flo", invites=0)
        _, nameless = self.member("no-name")
        ReferralAttribution.objects.create(
            link=self.link_for(nameless),
            registration=self.member("guest0", "guest0@example.com")[1],
            credited_at=timezone.now(),
        )

        rows = referrals.leaderboard(self.program)

        self.assertEqual(
            [(row.position, row.alias, row.confirmed) for row in rows],
            [(1, "Ada", 3), (2, "Bo", 2)],
        )

    def test_equal_counts_share_a_position(self):
        self.member_with_name("Ada", invites=2)
        self.member_with_name("Bo", invites=2)
        self.member_with_name("Cy", invites=1)

        rows = referrals.leaderboard(self.program)

        self.assertEqual([row.position for row in rows], [1, 1, 3])

    def test_the_list_is_capped(self):
        for index in range(28):
            self.member_with_name(f"Member{index:02d}", invites=1)

        self.assertEqual(len(referrals.leaderboard(self.program)), referrals.LEADERBOARD_SIZE)

    def test_the_page_draws_the_rows_and_marks_the_members_own(self):
        self.member_with_name("Ada", invites=2)
        own = self.link_for(self.inviter)
        referrals.submit_alias(own, "Inviter Name")
        referrals.decide_alias(own, ALIAS.APPROVED, actor_ref="user:1")
        ReferralAttribution.objects.create(
            link=own,
            registration=self.member("friend", "friend@example.com")[1],
            credited_at=timezone.now(),
        )

        self.client.force_login(self.inviter.user)
        response = self.client.get(self.dashboard_url())

        self.assertContains(response, "Leaderboard")
        self.assertContains(response, "Ada")
        self.assertContains(response, "Inviter Name")
        self.assertContains(response, "you")
        self.assertEqual(response.content.count(b'<span class="status-pill">you</span>'), 1)

    def test_an_empty_leaderboard_says_so(self):
        self.client.force_login(self.inviter.user)
        response = self.client.get(self.dashboard_url())

        self.assertContains(response, "No confirmed invites yet.")

    def test_no_invitee_appears_on_the_leaderboard(self):
        self.member_with_name("Ada", invites=1)

        self.client.force_login(self.inviter.user)
        response = self.client.get(self.dashboard_url())

        self.assertNotContains(response, "ada0@example.com")
        self.assertNotContains(response, "Ada0")


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class AliasTests(ReferralCampaignCase):
    def setUp(self):
        super().setUp()
        self.program.leaderboard_published = True
        self.program.save(update_fields=["leaderboard_published"])
        _, self.inviter = self.member("inviter")
        self.link = self.link_for(self.inviter)

    def submit(self, alias, user=None):
        self.client.force_login(user or self.inviter.user)
        return self.client.post(self.dashboard_url(), {"alias": alias})

    def test_a_name_is_accepted_and_waits_for_review(self):
        response = self.submit("Pipeline Ada")

        self.assertRedirects(
            response,
            f"{self.dashboard_url()}#referral-name-heading",
            fetch_redirect_response=False,
        )
        self.link.refresh_from_db()
        self.assertEqual(self.link.alias, "Pipeline Ada")
        self.assertEqual(self.link.alias_status, ALIAS.PENDING)
        self.assertEqual(referrals.leaderboard(self.program), [])

    def test_an_address_a_link_or_digits_are_not_names(self):
        for rejected in (
            "ada@example.com",
            "https://ada.example",
            "www.ada.example",
            "4915712345678",
        ):
            with self.subTest(alias=rejected):
                with self.assertRaises(referrals.ReferralAliasError):
                    referrals.clean_alias(rejected)

    def test_a_name_has_a_length(self):
        with self.assertRaises(referrals.ReferralAliasError):
            referrals.clean_alias("A")
        with self.assertRaises(referrals.ReferralAliasError):
            referrals.clean_alias("A" * 41)
        self.assertEqual(referrals.clean_alias("  Ada   Lovelace  "), "Ada Lovelace")

    def test_an_invalid_name_changes_nothing(self):
        referrals.submit_alias(self.link, "Ada")

        response = self.submit("ada@example.com")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Error:")
        self.link.refresh_from_db()
        self.assertEqual(self.link.alias, "Ada")

    def test_resubmitting_an_approved_name_keeps_it_approved(self):
        referrals.submit_alias(self.link, "Ada")
        referrals.decide_alias(self.link, ALIAS.APPROVED, actor_ref="user:1")

        self.submit("Ada")
        self.link.refresh_from_db()

        self.assertEqual(self.link.alias_status, ALIAS.APPROVED)
        self.submit("Grace")
        self.link.refresh_from_db()
        self.assertEqual(self.link.alias, "Grace")
        self.assertEqual(self.link.alias_status, ALIAS.PENDING)

    def test_an_excluded_member_cannot_save_a_name(self):
        referrals.set_link_excluded(self.link, True, actor_ref="user:1")

        self.submit("Ada")

        self.link.refresh_from_db()
        self.assertEqual(self.link.alias, "")

    def test_a_visitor_without_a_registration_cannot_save_a_name(self):
        response = self.submit("Ada", user=self.visitor("newcomer"))

        self.assertRedirects(response, self.dashboard_url(), fetch_redirect_response=False)
        self.assertFalse(ReferralLink.objects.exclude(alias="").exists())

    def test_an_anonymous_post_changes_nothing(self):
        self.program.leaderboard_published = False
        self.program.save(update_fields=["leaderboard_published"])
        response = self.client.post(self.dashboard_url(), {"alias": "Ada"})

        login_url = reverse("login")
        self.assertRedirects(
            response,
            f"{login_url}?next={self.dashboard_url()}",
            fetch_redirect_response=False,
        )
        self.link.refresh_from_db()
        self.assertEqual(self.link.alias, "")


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class SuccessPanelTests(ReferralCampaignCase):
    def campaign_page(self, user):
        self.client.force_login(user)
        return self.client.get(self.campaign_url())

    def test_a_confirmed_member_with_a_program_is_offered_the_link(self):
        _, member = self.member("member")
        link = self.link_for(member)

        response = self.campaign_page(member.user)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "data-referral-invite-row")
        self.assertContains(response, "Invite a friend")
        self.assertContains(response, f"http://testserver/courses/invite/{link.token}/")
        self.assertContains(response, f'href="{self.dashboard_url()}"')

    def test_no_program_means_no_invite_row(self):
        ReferralLink.objects.all().delete()
        self.program.delete()
        _, member = self.member("member")

        response = self.campaign_page(member.user)

        self.assertNotContains(response, "data-referral-invite-row")
        self.assertNotContains(response, "referral_copy.js")

    def test_an_unconfirmed_registration_is_offered_no_link_yet(self):
        _, member = self.member("later", confirmed=False)

        response = self.campaign_page(member.user)

        self.assertNotContains(response, "data-referral-invite-row")

    def test_an_excluded_member_is_offered_no_link(self):
        _, member = self.member("member")
        referrals.set_link_excluded(self.link_for(member), True, actor_ref="user:1")

        response = self.campaign_page(member.user)

        self.assertNotContains(response, "data-referral-invite-row")
