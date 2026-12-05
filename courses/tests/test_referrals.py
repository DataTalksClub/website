"""Campaign invitations: the link, the attribution and the credit.

The rules are in ``_docs/runbooks/referrals.md``; these hold each one up:

* a link exists only for a confirmed, approved registration, and only while
  the campaign's program is on (which no campaign's is by default);
* an opened link is stamped on the next registration created for that same
  campaign, and on nothing else: not another campaign, not a re-submission,
  not an already-registered member, never from a form field, never changed;
* credit is set once, when the invitee's registration is both email-confirmed
  and approved, and it is a count: the academic leaderboard never moves.

The pages are covered in ``test_referral_pages.py``.
"""

import re
from datetime import timedelta

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses import referrals
from courses.models import (
    Cohort,
    CourseRegistration,
    Enrollment,
    ReferralAttribution,
    ReferralLink,
    ReferralProgram,
    RegistrationCampaign,
)
from courses.registration_confirmation import confirm_registration_by_token
from courses.services import cross_sell
from courses.services.application_notifications import review_registration
from courses.tests.referral_support import (
    ReferralCampaignCase,
    complete_profile,
    create_member,
)
from courses.tests.registration_campaign_base import RegistrationCampaignBase

STATUS = CourseRegistration.Status
CONFIRM_LINK_PATTERN = re.compile(r"/accounts/confirm-email/([-:\w]+)/")


def other_campaign(course, slug="other"):
    """A second, live campaign with invitations on."""

    campaign = RegistrationCampaign.objects.create(
        slug=slug, title=slug.title(), current_course=course
    )
    ReferralProgram.objects.create(campaign=campaign, is_enabled=True)
    return campaign


class ProgramDefaultTests(RegistrationCampaignBase):
    """Invitations are off for every campaign until an operator turns them on."""

    def test_a_campaign_without_a_program_has_no_invitations(self):
        self.assertIsNone(referrals.program_for_campaign(self.campaign))
        self.assertIsNone(referrals.active_program(self.campaign))

    def test_the_invites_page_is_not_found_without_a_program(self):
        response = self.client.get(
            reverse("referral_dashboard", kwargs={"campaign_slug": self.campaign.slug})
        )

        self.assertEqual(response.status_code, 404)

    def test_a_switched_off_program_behaves_like_none(self):
        ReferralProgram.objects.create(campaign=self.campaign, is_enabled=False)

        self.assertIsNone(referrals.active_program(self.campaign))

    def test_a_closed_campaign_has_no_live_program(self):
        ReferralProgram.objects.create(campaign=self.campaign, is_enabled=True)
        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(is_active=False)
        self.campaign.refresh_from_db()

        self.assertIsNone(referrals.active_program(self.campaign))

    def test_publishing_requires_an_enabled_program_in_the_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReferralProgram.objects.create(campaign=self.campaign, leaderboard_published=True)

    def test_an_alias_and_its_review_state_exist_together(self):
        user, registration = create_member("solo", "solo@example.com", campaign=self.campaign)
        program = ReferralProgram.objects.create(campaign=self.campaign)
        link = ReferralLink.objects.create(registration=registration, program=program)
        link.alias = "Solo"

        with self.assertRaises(IntegrityError), transaction.atomic():
            link.save(update_fields=["alias"])


class LinkTests(ReferralCampaignCase):
    def test_a_link_is_issued_only_for_a_confirmed_approved_registration(self):
        _, unconfirmed = self.member("unconfirmed", confirmed=False)
        _, pending = self.member("pending", status=STATUS.PENDING)
        _, rejected = self.member("rejected", status=STATUS.REJECTED)
        _, member = self.member("member")

        self.assertIsNone(referrals.link_for_registration(unconfirmed, self.program))
        self.assertIsNone(referrals.link_for_registration(pending, self.program))
        self.assertIsNone(referrals.link_for_registration(rejected, self.program))
        self.assertIsNotNone(referrals.link_for_registration(member, self.program))

    def test_a_link_belongs_to_its_own_campaign_only(self):
        _, member = self.member("member")

        foreign = other_campaign(self.course, "elsewhere").referral_program
        self.assertIsNone(referrals.link_for_registration(member, foreign))

    def test_the_token_is_opaque_and_stable(self):
        _, member = self.member("member")
        # A one-digit id turns up in most random tokens; this one cannot.
        CourseRegistration.objects.filter(pk=member.pk).update(id=48372917)
        member = CourseRegistration.objects.get(pk=48372917)

        link = self.link_for(member)

        self.assertNotIn("48372917", link.token)
        self.assertGreaterEqual(len(link.token), 20)
        self.assertEqual(self.link_for(member).pk, link.pk)

    def test_the_invite_url_is_built_on_the_request_host(self):
        _, member = self.member("member")
        link = self.link_for(member)
        request = self.session_request()

        url = referrals.invite_url(request, link)

        self.assertEqual(url, f"http://testserver/courses/invite/{link.token}/")


class InviteClickTests(ReferralCampaignCase):
    def setUp(self):
        super().setUp()
        _, self.inviter = self.member("inviter")
        self.link = self.link_for(self.inviter)

    def course_page(self, cohort=None):
        cohort = cohort or self.course
        return reverse("course_family", kwargs={"course_slug": cohort.course.slug})

    def test_an_opened_link_lands_on_the_course_page_and_is_remembered(self):
        response = self.client.get(self.invite_url(self.link))

        self.assertRedirects(response, self.course_page(), fetch_redirect_response=False)
        self.assertEqual(self.remembered()[str(self.campaign.pk)]["link"], self.link.pk)

    def test_a_campaign_without_a_cohort_lands_on_its_registration_page(self):
        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(current_course=None)

        response = self.client.get(self.invite_url(self.link))

        self.assertRedirects(response, self.campaign_url(), fetch_redirect_response=False)
        self.assertEqual(self.remembered()[str(self.campaign.pk)]["link"], self.link.pk)

    def test_a_hidden_cohort_lands_on_the_registration_page(self):
        Cohort.objects.filter(pk=self.course.pk).update(visible=False)

        response = self.client.get(self.invite_url(self.link))

        self.assertRedirects(response, self.campaign_url(), fetch_redirect_response=False)

    def test_an_unknown_token_is_not_remembered(self):
        response = self.client.get(reverse("referral_invite", kwargs={"token": "not-a-token"}))

        self.assertRedirects(response, reverse("course_list"), fetch_redirect_response=False)
        self.assertEqual(self.remembered(), {})

    def test_a_switched_off_program_stops_resolving_links(self):
        self.program.is_enabled = False
        self.program.save(update_fields=["is_enabled"])

        self.client.get(self.invite_url(self.link))

        self.assertEqual(self.remembered(), {})

    def test_an_excluded_inviter_stops_resolving_the_link(self):
        referrals.set_link_excluded(self.link, True, actor_ref="user:1")

        self.client.get(self.invite_url(self.link))

        self.assertEqual(self.remembered(), {})

    def test_an_inviter_who_lost_their_place_stops_resolving_the_link(self):
        CourseRegistration.objects.filter(pk=self.inviter.pk).update(status=STATUS.REJECTED)

        self.assertIsNone(referrals.resolve_invite(self.link.token))

    def test_a_closed_campaign_stops_resolving_links(self):
        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(is_active=False)

        self.assertIsNone(referrals.resolve_invite(self.link.token))

    def test_an_expired_memory_is_not_attributed(self):
        self.client.get(self.invite_url(self.link))
        remembered = self.remembered()
        remembered[str(self.campaign.pk)]["at"] = (
            timezone.now() - referrals.INVITE_MEMORY - timedelta(seconds=1)
        ).isoformat()
        session = self.client.session
        session[referrals.SESSION_INVITE_KEY] = remembered
        session.save()

        self.register(self.visitor("invitee"))

        self.assertEqual(ReferralAttribution.objects.count(), 0)

    def test_marketing_parameters_travel_on_but_nothing_else_does(self):
        response = self.client.get(
            f"{self.invite_url(self.link)}"
            "?utm_source=twitter&utm_campaign=de27&src=xsell&from=x&ref=9"
        )

        self.assertRedirects(
            response,
            f"{self.course_page()}?utm_source=twitter&utm_campaign=de27",
            fetch_redirect_response=False,
        )

    def test_the_redirect_is_never_cached(self):
        response = self.client.get(self.invite_url(self.link))

        self.assertIn("no-store", response["Cache-Control"])


class AttributionTests(ReferralCampaignCase):
    def setUp(self):
        super().setUp()
        _, self.inviter = self.member("inviter")
        self.link = self.link_for(self.inviter)

    def invitee_registration(self, campaign=None):
        return CourseRegistration.objects.get(
            campaign=campaign or self.campaign, email="invitee@example.com"
        )

    def test_a_registration_after_an_opened_link_is_attributed_once(self):
        self.client.get(self.invite_url(self.link))
        invitee = self.visitor("invitee")

        self.assertEqual(self.register(invitee).status_code, 200)
        self.register(invitee)

        registration = self.invitee_registration()
        attribution = ReferralAttribution.objects.get(registration=registration)
        self.assertEqual(attribution.link, self.link)
        self.assertIsNone(attribution.credited_at)
        self.assertEqual(CourseRegistration.objects.filter(user=invitee).count(), 1)
        # The memory is consumed: an opened link attaches to one registration.
        self.assertEqual(self.remembered(), {})

    def test_nothing_is_attributed_without_an_opened_link(self):
        invitee = self.visitor("invitee")

        self.register(
            invitee,
            referral_link_id=self.link.pk,
            referrer=self.inviter.email,
            referral_invite=self.link.pk,
        )

        self.assertEqual(ReferralAttribution.objects.count(), 0)

    def test_another_campaigns_link_is_never_attributed(self):
        other = other_campaign(self.course)
        _, other_inviter = create_member("other", "other@example.com", campaign=other)
        self.client.get(self.invite_url(self.link_for(other_inviter)))
        invitee = self.visitor("invitee")

        self.register(invitee)

        self.assertEqual(ReferralAttribution.objects.count(), 0)
        # The other campaign's memory is left where it was: it is not this one's.
        self.assertEqual(list(self.remembered()), [str(other.pk)])

    def test_an_already_registered_member_leaves_no_attribution(self):
        self.client.get(self.invite_url(self.link))
        _, early = self.member("early")

        self.register(early.user)

        self.assertEqual(ReferralAttribution.objects.count(), 0)
        self.assertFalse(hasattr(early, "referral_attribution"))

    def test_the_inviters_own_link_does_not_credit_them(self):
        self.client.get(self.invite_url(self.link))

        self.register(self.inviter.user)

        self.assertEqual(ReferralAttribution.objects.count(), 0)

    def test_a_same_account_registration_is_never_credited(self):
        """One account, two addresses on one campaign: still one person."""

        _, member = self.member("twin")
        link = self.link_for(member)
        twin = CourseRegistration.objects.create(
            campaign=self.campaign,
            user=member.user,
            email="twin-second@example.com",
            name="Twin",
            country="Canada",
            region="North America",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
        )
        ReferralAttribution.objects.create(link=link, registration=twin)

        self.assertFalse(referrals.credit_registration(twin))

    def test_cross_sell_copies_are_never_attributed(self):
        source = CourseRegistration.objects.create(
            campaign=self.campaign,
            email="source@example.com",
            name="Source",
            country="Canada",
            region="North America",
            role=CourseRegistration.Role.DATA_ENGINEER,
        )
        target = RegistrationCampaign.objects.create(
            slug="elsewhere", title="Elsewhere", current_course=self.course
        )

        created = cross_sell.register_suggested(source, [target])

        self.assertEqual(len(created), 1)
        self.assertEqual(ReferralAttribution.objects.count(), 0)

    def test_attribution_never_changes_after_it_is_stamped(self):
        self.client.get(self.invite_url(self.link))
        self.register(self.visitor("invitee"))
        registration = self.invitee_registration()
        _, later = self.member("later")
        request = self.session_request()
        referrals.remember_invite(request, self.link_for(later))

        self.assertIsNone(referrals.attribute_registration(request, registration))

        self.assertEqual(ReferralAttribution.objects.get(registration=registration).link, self.link)


class SignInSurvivalTests(ReferralCampaignCase):
    """An opened invite travels with the browser session through the real sign-in.

    The sign-in gate is on: an anonymous visitor who opened a link creates an
    account or signs in before the campaign form. The invite is remembered
    server-side, so it survives the session-key rotation signing in performs,
    and it leaves with the session at sign-out.
    """

    PASSWORD = "a-sufficiently-long-password-1"

    def setUp(self):
        super().setUp()
        # allauth's confirmation cooldown and rate limits live in the cache.
        cache.clear()
        _, self.inviter = self.member("inviter")
        self.link = self.link_for(self.inviter)

    def registration_of(self, user):
        return CourseRegistration.objects.get(user=user, campaign=self.campaign)

    def verified_visitor(self, username):
        """A member whose address is confirmed, so a password login is accepted."""

        invitee = self.visitor(username)
        EmailAddress.objects.create(user=invitee, email=invitee.email, verified=True, primary=True)
        return invitee

    def test_the_invite_survives_signing_in(self):
        self.client.get(self.invite_url(self.link))
        invitee = self.verified_visitor("invitee")

        self.client.post("/accounts/login/", {"login": invitee.email, "password": "test"})

        self.assertIn("_auth_user_id", self.client.session)
        self.assertEqual(self.remembered()[str(self.campaign.pk)]["link"], self.link.pk)

        self.client.post(self.campaign_url(), {"accepted_newsletter": "on"})

        attribution = ReferralAttribution.objects.get(registration=self.registration_of(invitee))
        self.assertEqual(attribution.link, self.link)

    def test_the_invite_survives_signing_up_and_confirming_the_address(self):
        self.client.get(self.invite_url(self.link))

        self.client.post(
            "/accounts/signup/",
            {
                "email": "new@example.invalid",
                "password1": self.PASSWORD,
                "password2": self.PASSWORD,
            },
        )
        delivery = EmailDelivery.objects.get(recipient_email="new@example.invalid")
        match = CONFIRM_LINK_PATTERN.search(delivery.context_data["verify_url"])
        assert match is not None
        key = match.group(1)
        self.client.post(reverse("account_confirm_email", args=[key]))
        invitee = User.objects.get(email="new@example.invalid")

        self.assertEqual(int(self.client.session["_auth_user_id"]), invitee.pk)
        self.assertEqual(self.remembered()[str(self.campaign.pk)]["link"], self.link.pk)
        complete_profile(invitee, "New Member")

        self.client.post(self.campaign_url(), {"accepted_newsletter": "on"})

        attribution = ReferralAttribution.objects.get(registration=self.registration_of(invitee))
        self.assertEqual(attribution.link, self.link)
        # The account confirmation already proved the address.
        self.assertIsNotNone(attribution.credited_at)

    def test_signing_out_takes_the_invite_with_it(self):
        self.client.get(self.invite_url(self.link))
        invitee = self.verified_visitor("invitee")
        self.client.post("/accounts/login/", {"login": invitee.email, "password": "test"})

        self.client.post("/accounts/logout/")

        self.assertEqual(self.remembered(), {})


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class CreditTests(ReferralCampaignCase):
    def setUp(self):
        super().setUp()
        _, self.inviter = self.member("inviter")
        self.link = self.link_for(self.inviter)

    def invited(self, campaign=None, application=False, **member_kwargs):
        """A visitor opened the inviter's link and registered; still unconfirmed."""

        self.client.get(self.invite_url(self.link))
        invitee = self.visitor("invitee", **member_kwargs)
        answers = (
            {"experience": "3 years of pipelines", "accepted_nebius_sharing": "on"}
            if application
            else {}
        )
        self.register(invitee, campaign=campaign, **answers)
        return CourseRegistration.objects.get(campaign=campaign or self.campaign, user=invitee)

    def assert_credited(self, registration):
        attribution = ReferralAttribution.objects.get(registration=registration)
        self.assertIsNotNone(attribution.credited_at)
        return attribution

    def test_submitting_alone_earns_nothing(self):
        """An open campaign approves at submit; that alone proves no address."""

        registration = self.invited()

        self.assertEqual(registration.status, STATUS.APPROVED)
        self.assertFalse(registration.email_confirmed)
        self.assertIsNone(ReferralAttribution.objects.get(registration=registration).credited_at)

    def test_email_confirmation_credits_once(self):
        registration = self.invited()

        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)
        first = self.assert_credited(registration)
        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)
        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)

        again = self.assert_credited(registration)
        self.assertEqual(again.credited_at, first.credited_at)
        self.assertEqual(referrals.invite_counts(self.link).confirmed, 1)
        self.assertEqual(referrals.invite_counts(self.link).waiting, 0)

    def test_an_expired_confirmation_link_credits_nothing(self):
        registration = self.invited()
        CourseRegistration.objects.filter(pk=registration.pk).update(
            email_confirmation_sent_at=timezone.now() - timedelta(days=30)
        )

        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)

        self.assertIsNone(ReferralAttribution.objects.get(registration=registration).credited_at)

    def test_a_verified_account_is_credited_at_submit(self):
        """A member whose account address is already verified has nothing left to prove."""

        self.client.get(self.invite_url(self.link))
        invitee = self.visitor("invitee")
        EmailAddress.objects.create(user=invitee, email=invitee.email, verified=True, primary=True)

        self.register(invitee)

        self.assert_credited(self.invited_registration())

    def invited_registration(self):
        return CourseRegistration.objects.get(email="invitee@example.com")

    def test_an_approval_campaign_credits_only_once_approved(self):
        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(requires_approval=True)
        registration = self.invited(application=True)
        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)

        registration.refresh_from_db()
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(registration.status, STATUS.PENDING)
        self.assertIsNone(ReferralAttribution.objects.get(registration=registration).credited_at)

        review_registration(registration, STATUS.APPROVED)
        self.assert_credited(registration)

    def test_a_rejected_application_never_credits(self):
        RegistrationCampaign.objects.filter(pk=self.campaign.pk).update(requires_approval=True)
        registration = self.invited(application=True)
        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)

        review_registration(registration, STATUS.REJECTED)

        self.assertIsNone(ReferralAttribution.objects.get(registration=registration).credited_at)

    def test_a_switched_off_program_credits_nothing_until_it_is_back_on(self):
        registration = self.invited()
        referrals.set_program_settings(
            self.campaign, is_enabled=False, leaderboard_published=False, actor_ref="user:1"
        )

        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)
        self.assertIsNone(ReferralAttribution.objects.get(registration=registration).credited_at)

        referrals.set_program_settings(
            self.campaign, is_enabled=True, leaderboard_published=False, actor_ref="user:1"
        )
        self.assert_credited(registration)

    def test_an_excluded_inviter_earns_nothing_until_restored(self):
        registration = self.invited()
        referrals.set_link_excluded(self.link, True, actor_ref="user:1")

        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)
        self.assertIsNone(ReferralAttribution.objects.get(registration=registration).credited_at)

        referrals.set_link_excluded(self.link, False, actor_ref="user:1")
        self.assert_credited(registration)

    def test_an_inviter_who_loses_their_place_earns_nothing_until_reviewed(self):
        """The link was live at the click; the inviter was rejected before the confirmation."""

        registration = self.invited()
        CourseRegistration.objects.filter(pk=self.inviter.pk).update(status=STATUS.REJECTED)
        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)
        self.assertIsNone(ReferralAttribution.objects.get(registration=registration).credited_at)

        review_registration(self.inviter, STATUS.APPROVED)

        self.assert_credited(registration)

    def test_credit_is_a_count_not_a_course_point(self):
        _, learner = self.member("learner")
        enrollment = Enrollment.objects.create(
            student=learner.user, course=self.course, total_score=7
        )
        self.link = self.link_for(learner)
        registration = self.invited()

        confirm_registration_by_token(CourseRegistration, registration.email_confirmation_token)

        enrollment.refresh_from_db()
        self.assertEqual(enrollment.total_score, 7)
        self.assertEqual(Enrollment.objects.count(), 1)
