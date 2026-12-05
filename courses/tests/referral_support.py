"""Shared fixtures for the invitation tests (``test_referrals*.py``).

The production sign-in gate is on here: registering means a signed-in member
with a complete profile posts the campaign form, which is the only way a
registration is created on the live site.
"""

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses import referrals
from courses.models import CourseRegistration, LearnerProfile, ReferralLink, ReferralProgram
from courses.tests.registration_campaign_base import RegistrationCampaignBase


def complete_profile(user, name):
    """A learner profile that has already passed the registration gate."""

    LearnerProfile.objects.update_or_create(
        user=user,
        defaults={
            "certificate_name": name,
            "country": "Canada",
            "region": "North America",
            "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
            "profile_confirmed_at": timezone.now(),
        },
    )


def create_member(username, email, *, campaign=None, registered=True, confirmed=True, status=None):
    """A signed-in member, optionally already registered and (by default) confirmed."""

    user = User.objects.create_user(username=username, email=email, password="test")
    complete_profile(user, username.title())
    registration = None
    if registered:
        assert campaign is not None, "a registered member needs a campaign"
        status = status or CourseRegistration.Status.APPROVED
        registration = CourseRegistration.objects.create(
            campaign=campaign,
            user=user,
            email=email,
            name=username.title(),
            country="Canada",
            region="North America",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=status,
            email_confirmed=confirmed,
            email_confirmation_confirmed_at=timezone.now() if confirmed else None,
        )
    return user, registration


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class ReferralCampaignCase(RegistrationCampaignBase):
    """A campaign whose invitation program an operator has switched on."""

    def setUp(self):
        super().setUp()
        self.program = ReferralProgram.objects.create(campaign=self.campaign, is_enabled=True)

    def member(self, username, email=None, **kwargs):
        email = email or f"{username}@example.com"
        return create_member(username, email, campaign=self.campaign, **kwargs)

    def visitor(self, username="visitor", email=None):
        """A signed-in member who has not registered on the campaign yet."""

        return create_member(username, email or f"{username}@example.com", registered=False)[0]

    def link_for(self, registration: CourseRegistration) -> ReferralLink:
        """The registration's link: a fixture may not continue without one."""

        program = referrals.active_program(registration.campaign)
        assert program is not None, "the campaign's program should be on"
        link = referrals.link_for_registration(registration, program)
        assert link is not None, "the registration should be issued a link"
        return link

    def invite_url(self, link):
        return reverse("referral_invite", kwargs={"token": link.token})

    def dashboard_url(self, campaign=None):
        return reverse(
            "referral_dashboard",
            kwargs={"campaign_slug": (campaign or self.campaign).slug},
        )

    def register(self, user, campaign=None, **extra):
        """Register a signed-in member through the campaign form."""

        self.client.force_login(user)
        url = reverse(
            "registration_campaign", kwargs={"campaign_slug": (campaign or self.campaign).slug}
        )
        return self.client.post(url, {"accepted_newsletter": "on", **extra})

    def remembered(self):
        """The invites remembered in the test client's session, by campaign id."""

        return self.client.session.get(referrals.SESSION_INVITE_KEY, {})

    def session_request(self):
        """A bare request carrying the test client's session, for service calls."""

        request = RequestFactory().get("/")
        request.session = self.client.session
        request.user = AnonymousUser()
        return request
