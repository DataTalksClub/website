"""Personal invite links on every course (courses/services/invite_links.py).

The CMP referral program, generalised: a member's link is
``/courses/<family>?ref=<code>``; a visit is remembered per campaign, and the
visitor's later registration for that campaign records ``referred_by``.
"""

from __future__ import annotations

import time
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.sessions.backends.db import SessionStore
from django.template.loader import render_to_string
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, CourseRegistration, InviteCode, RegistrationCampaign
from courses.services import invite_links
from courses.services.invite_links import (
    SESSION_KEY,
    InviteLink,
    attribute_invite_referrer,
    campaign_inviter_counts,
    invite_code_for,
    invite_link_for_family,
)
from courses.share_links import X_POST_LIMIT, x_post_length
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from onboarding.tests.helpers import answered_member


def _link(user, family) -> InviteLink:
    link = invite_link_for_family(user, family)
    assert link is not None
    return link


def _confirmed_registration(campaign, user, **extra) -> CourseRegistration:
    return CourseRegistration.objects.create(
        campaign=campaign,
        course=campaign.current_course,
        user=user,
        email=user.email,
        name="Inviter",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        email_confirmed=True,
        **extra,
    )


@override_settings(CANONICAL_ORIGIN="https://datatalks.club")
class InviteLinkTestBase(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
        self.family = self.course.course
        self.inviter = User.objects.create_user(
            username="inviter", email="inviter@example.com", password="test"
        )
        # An imported open-campaign row stays "pending": it must still invite.
        self.inviter_registration = _confirmed_registration(
            self.campaign, self.inviter, status=CourseRegistration.Status.PENDING
        )
        self.code = invite_code_for(self.inviter)

    def family_url(self, family=None):
        family = family or self.family
        return reverse("course_family", kwargs={"course_slug": family.slug})

    def invite_url(self, family=None, code=None):
        return f"{self.family_url(family)}?ref={code or self.code}"

    def register_signed_user(self):
        user = self.create_signed_user()
        self.client.force_login(answered_member(user))
        response = self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())
        # The registration form posts and redirects back to the #register section.
        self.assertEqual(response.status_code, 302)
        return CourseRegistration.objects.get(campaign=self.campaign, user=user)


class InviteCodeTests(InviteLinkTestBase):
    def test_the_code_is_random_short_and_stable(self):
        self.assertRegex(self.code, r"^[a-z2-9]{8}$")
        self.assertEqual(invite_code_for(self.inviter), self.code)
        self.assertEqual(InviteCode.objects.filter(user=self.inviter).count(), 1)
        self.assertNotIn(str(self.inviter.pk), self.code)
        self.assertNotIn("inviter", self.code)

    def test_two_members_get_different_codes(self):
        other = User.objects.create_user(username="o", email="o@example.com", password="x")
        self.assertNotEqual(invite_code_for(other), self.code)

    def test_one_code_serves_every_course(self):
        other_cohort = Cohort.objects.create(slug="ml-zoomcamp-2026", title="ML Zoomcamp 2026")
        other_campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=other_cohort
        )
        _confirmed_registration(other_campaign, self.inviter)

        llm = _link(self.inviter, self.family)
        ml = _link(self.inviter, other_cohort.course)

        self.assertEqual(llm.url, f"https://datatalks.club/courses/llm-zoomcamp?ref={self.code}")
        self.assertEqual(ml.url, f"https://datatalks.club/courses/ml-zoomcamp?ref={self.code}")


class WhoHasALinkTests(InviteLinkTestBase):
    def test_a_confirmed_registrant_of_an_open_campaign_has_one(self):
        link = _link(self.inviter, self.family)
        self.assertIsNotNone(link)
        self.assertEqual(link.course_title, self.family.title)
        self.assertEqual(link.joined_count, 0)

    def test_nobody_else_has_one(self):
        stranger = User.objects.create_user(username="s", email="s@example.com", password="x")
        from django.contrib.auth.models import AnonymousUser

        self.assertIsNone(invite_link_for_family(stranger, self.family))
        self.assertIsNone(invite_link_for_family(AnonymousUser(), self.family))

    def test_an_unconfirmed_or_rejected_registration_cannot_invite(self):
        self.inviter_registration.email_confirmed = False
        self.inviter_registration.save()
        self.assertIsNone(invite_link_for_family(self.inviter, self.family))

        self.inviter_registration.email_confirmed = True
        self.inviter_registration.status = CourseRegistration.Status.REJECTED
        self.inviter_registration.save()
        self.assertIsNone(invite_link_for_family(self.inviter, self.family))

    def test_an_approval_campaign_needs_an_approved_registration(self):
        self.campaign.requires_approval = True
        self.campaign.save()
        self.assertIsNone(invite_link_for_family(self.inviter, self.family))

        self.inviter_registration.status = CourseRegistration.Status.APPROVED
        self.inviter_registration.save()
        self.assertIsNotNone(invite_link_for_family(self.inviter, self.family))

    def test_a_family_without_an_active_campaign_has_no_link(self):
        self.campaign.is_active = False
        self.campaign.save()
        self.assertIsNone(invite_link_for_family(self.inviter, self.family))

    def test_the_cohort_page_exposes_the_link_to_its_registrant_only(self):
        self.client.force_login(answered_member(self.inviter))
        response = self.client.get(self.course_url())
        self.assertEqual(response.context["invite_link"].url.split("?ref=")[1], self.code)

        self.client.logout()
        response = self.client.get(self.course_url())
        self.assertIsNone(response.context["invite_link"])

    def test_the_share_on_x_link_carries_the_personal_url(self):
        link = _link(self.inviter, self.family)
        parts = urlsplit(link.x_share_url)
        self.assertEqual(
            f"{parts.scheme}://{parts.netloc}{parts.path}", "https://x.com/intent/post"
        )
        query = parse_qs(parts.query)
        self.assertEqual(query["url"], [link.url])
        self.assertIn("@DataTalksClub", query["text"][0])

    def test_the_invite_share_text_is_the_shared_course_draft(self):
        """One draft with the checklist step: learner voice, no link in the text.

        The link rides only in the intent's ``url`` parameter and the native
        share sheet's ``url`` field, so it never appears twice.
        """

        self.course.start_date = timezone.now().date() + timedelta(days=30)
        self.course.save(update_fields=["start_date"])
        link = _link(self.inviter, self.family)

        self.assertTrue(link.share_text.endswith("\n\nJoin me:"))
        self.assertNotIn("http", link.share_text)
        self.assertIn("@DataTalksClub", link.share_text)
        self.assertIn(f"{self.course.start_date:%b} {self.course.start_date.day}", link.share_text)
        query = parse_qs(urlsplit(link.x_share_url).query)
        self.assertEqual(query["text"], [link.share_text])
        self.assertEqual(query["url"], [link.url])

    def test_both_share_buttons_on_the_cohort_page_share_one_intent(self):
        """The checklist step and the invite panel decode to one post, one link.

        The page shows the running 2026 edition while the family promotes a
        newer edition that starts later; both rendered "Share on X" buttons
        still carry the same text -- the panel's draft, named for the
        promoted edition's start date -- and the member's single personal
        link in the intent's ``url`` parameter.
        """

        viewed_start = timezone.localdate() - timedelta(days=60)
        promoted_start = timezone.localdate() + timedelta(days=60)
        self.course.start_date = viewed_start
        self.course.save(update_fields=["start_date"])
        newer = Cohort.objects.create(
            slug="llm-zoomcamp-2027",
            title="LLM Zoomcamp 2027",
            year=2027,
            course=self.family,
            start_date=promoted_start,
        )
        newer_campaign = RegistrationCampaign.objects.create(
            slug="llm-zoomcamp-2027",
            title="LLM Zoomcamp 2027",
            edition_label="2027 cohort",
            current_course=newer,
        )
        _confirmed_registration(newer_campaign, self.inviter)

        self.client.force_login(answered_member(self.inviter))
        response = self.client.get(self.course_url())
        link = response.context["invite_link"]
        body = response.content.decode()
        start = body.index('<section class="cohort-setup"')
        card = body[start : body.index("</section>", start)]
        intents = [
            part.split('"')[0].replace("&amp;", "&")
            for part in card.split('href="')[1:]
            if part.startswith("https://x.com/intent/post?")
        ]
        self.assertEqual(len(intents), 2)
        checklist_intent, panel_intent = intents
        self.assertEqual(checklist_intent, panel_intent)

        params = parse_qs(urlsplit(panel_intent).query)
        self.assertEqual(params["url"], [link.url])
        self.assertTrue(link.url.endswith(f"?ref={self.code}"))
        text = params["text"][0]
        self.assertIn("\n\nJoin me:", text)
        self.assertNotIn("http", text)
        self.assertIn("@DataTalksClub", text)
        self.assertIn("building, evaluating and monitoring production LLM applications", text)
        # One draft, built from the promoted edition: its start date, never
        # the running edition's (which would put two posts on one page).
        self.assertIn(f"{promoted_start:%b} {promoted_start.day}", text)
        self.assertNotIn(f"{viewed_start:%b} {viewed_start.day}", text)
        self.assertLessEqual(x_post_length(text, link.url), X_POST_LIMIT)


class AttributionTests(InviteLinkTestBase):
    def test_a_visit_then_a_registration_records_the_inviter(self):
        self.client.get(self.invite_url())
        registration = self.register_signed_user()
        self.assertEqual(registration.referred_by_id, self.inviter_registration.pk)

    def test_an_anonymous_visit_survives_signing_in(self):
        response = self.client.get(self.invite_url())
        self.assertEqual(response.status_code, 200)
        registration = self.register_signed_user()  # force_login keeps the session
        self.assertEqual(registration.referred_by_id, self.inviter_registration.pk)

    def test_the_slashed_alias_redirect_keeps_the_code(self):
        response = self.client.get(f"{self.family_url()}/?ref={self.code}")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], self.invite_url())
        self.client.get(response["Location"])
        registration = self.register_signed_user()
        self.assertEqual(registration.referred_by_id, self.inviter_registration.pk)

    def test_the_registration_page_remembers_the_visit_too(self):
        self.client.get(f"{self.campaign_url()}?ref={self.code}")
        registration = self.register_signed_user()
        self.assertEqual(registration.referred_by_id, self.inviter_registration.pk)

    def test_a_registration_without_a_visit_has_no_inviter(self):
        registration = self.register_signed_user()
        self.assertIsNone(registration.referred_by_id)

    def test_unknown_and_malformed_codes_are_ignored(self):
        for code in ("zzzzzzzz", "../../x", "", "A" * 40):
            self.client.get(self.invite_url(code=code) if code else self.family_url() + "?ref=")
        self.assertNotIn(SESSION_KEY, self.client.session)
        registration = self.register_signed_user()
        self.assertIsNone(registration.referred_by_id)

    def test_the_visitor_sees_nothing_about_the_inviter(self):
        response = self.client.get(self.invite_url())
        self.assertNotContains(response, "inviter@example.com")
        self.assertNotContains(response, "Inviter")
        self.assertNotContains(response, "invited by", status_code=200)

    def test_self_referral_is_ignored(self):
        self.client.force_login(answered_member(self.inviter))
        self.client.get(self.invite_url())
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_opening_your_own_link_signed_out_and_registering_again_attributes_nothing(self):
        self.client.get(self.invite_url())  # anonymous: the code is not known to be theirs
        self.client.force_login(answered_member(self.inviter))
        self.client.post(self.campaign_url(), self.blank_optional_logged_in_payload())
        self.inviter_registration.refresh_from_db()
        self.assertIsNone(self.inviter_registration.referred_by_id)
        self.assertEqual(CourseRegistration.objects.filter(campaign=self.campaign).count(), 1)

    def test_an_expired_visit_does_not_attribute(self):
        self.client.get(self.invite_url())
        session = self.client.session
        entry = session[SESSION_KEY][str(self.campaign.pk)]
        entry["at"] -= int(invite_links.ATTRIBUTION_WINDOW.total_seconds()) + 60
        session[SESSION_KEY] = {str(self.campaign.pk): entry}
        session.save()
        registration = self.register_signed_user()
        self.assertIsNone(registration.referred_by_id)

    def test_an_invite_to_one_course_does_not_leak_into_another(self):
        other_cohort = Cohort.objects.create(slug="ml-zoomcamp-2026", title="ML Zoomcamp 2026")
        other_campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=other_cohort
        )
        _confirmed_registration(other_campaign, self.inviter)
        self.client.get(self.invite_url(family=other_cohort.course))

        registration = self.register_signed_user()  # registers for LLM Zoomcamp

        self.assertIsNone(registration.referred_by_id)
        self.assertIn(str(other_campaign.pk), self.client.session[SESSION_KEY])

    def test_an_inviter_who_is_not_registered_for_the_course_attributes_nothing(self):
        other_cohort = Cohort.objects.create(slug="ml-zoomcamp-2026", title="ML Zoomcamp 2026")
        RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=other_cohort
        )
        self.client.get(self.invite_url(family=other_cohort.course))
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_an_existing_referrer_is_never_overwritten(self):
        source_cohort = Cohort.objects.create(slug="de-zoomcamp-2026", title="DE Zoomcamp 2026")
        source_campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp", title="DE Zoomcamp", current_course=source_cohort
        )
        source = CourseRegistration.objects.create(
            campaign=source_campaign, email="x@example.com", email_confirmed=True
        )
        registration = CourseRegistration.objects.create(
            campaign=self.campaign, email="new@example.com", referred_by=source
        )
        request = RequestFactory().get("/")
        session = SessionStore()
        session[SESSION_KEY] = {
            str(self.campaign.pk): {
                "registration": self.inviter_registration.pk,
                "at": int(time.time()),
            }
        }
        request.session = session
        self.assertFalse(attribute_invite_referrer(request, registration))
        registration.refresh_from_db()
        self.assertEqual(registration.referred_by_id, source.pk)

    def test_the_inviter_sees_how_many_registered_with_the_link(self):
        pending = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            email="pending-invite@example.com",
            referred_by=self.inviter_registration,
            email_confirmed=False,
        )
        self.assertEqual(_link(self.inviter, self.family).joined_count, 0)

        self.client.get(self.invite_url())
        registration = self.register_signed_user()
        self.assertEqual(registration.referred_by_id, self.inviter_registration.pk)
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(_link(self.inviter, self.family).joined_count, 1)

        pending.email_confirmed = True
        pending.save(update_fields=["email_confirmed"])
        self.assertEqual(_link(self.inviter, self.family).joined_count, 2)


class InviterCountTests(InviteLinkTestBase):
    def test_counts_same_campaign_referrals_only(self):
        for index in range(2):
            CourseRegistration.objects.create(
                campaign=self.campaign,
                email=f"friend{index}@example.com",
                referred_by=self.inviter_registration,
            )
        other_cohort = Cohort.objects.create(slug="ml-zoomcamp-2026", title="ML Zoomcamp 2026")
        other_campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=other_cohort
        )
        # A cross-sell: suggested by the LLM registration, made on ML Zoomcamp.
        CourseRegistration.objects.create(
            campaign=other_campaign,
            email="xsell@example.com",
            referred_by=self.inviter_registration,
        )

        rows = campaign_inviter_counts(self.campaign)
        self.assertEqual(
            [(row.registration.pk, row.invited) for row in rows],
            [(self.inviter_registration.pk, 2)],
        )
        self.assertEqual(campaign_inviter_counts(other_campaign), [])


class InviteSurfaceTests(InviteLinkTestBase):
    def test_the_include_renders_copy_and_share(self):
        link = _link(self.inviter, self.family)
        html = render_to_string("courses/_invite_link.html", {"invite_link": link})
        self.assertIn(f'data-invite-copy="{link.url}"', html)
        self.assertIn("https://x.com/intent/post?", html)
        self.assertIn("Share on X", html)
        self.assertIn("courses/invite_link.js", html)
        # The link sits in a read-only copy field, the Copy button attached to it.
        field = html[html.index('<div class="copy-field">') :]
        self.assertIn(f'value="{link.url}"', field[: field.index("</div>")])
        self.assertIn("readonly", field[: field.index("</div>")])
        self.assertIn(">Copy link</button>", field[: field.index("</div>")])
        self.assertEqual(render_to_string("courses/_invite_link.html", {}).strip(), "")

    def test_the_member_home_course_rows_carry_no_invite(self):
        """Owner 2026-12-09: "let's not make invite intrusive"; it lives on the cohort page."""

        self.client.force_login(answered_member(self.inviter))
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Your courses")
        self.assertNotContains(response, "data-invite-copy")
        self.assertNotContains(response, "Invite a friend")
        self.assertNotContains(response, f"?ref={self.code}")

    def test_the_registration_done_state_offers_no_invite(self):
        self.client.get(self.invite_url())
        user = self.create_signed_user()
        self.client.force_login(answered_member(user))
        # The done state is the course page's #register section the POST returns to.
        response = self.client.post(
            self.campaign_url(), self.blank_optional_logged_in_payload(), follow=True
        )
        self.assertNotContains(response, "?ref=")
        self.assertNotContains(response, "Invite a friend")
        self.assertNotContains(response, "intent/")


class InviteQueryBudgetTests(InviteLinkTestBase):
    def test_more_courses_do_not_cost_more_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from courses.services.invite_links import invite_links_for_families

        def measure(families):
            with CaptureQueriesContext(connection) as captured:
                links = invite_links_for_families(self.inviter, families)
            return len(captured.captured_queries), links

        one, _ = measure([self.family])
        families = [self.family]
        for slug in ("ml-zoomcamp", "de-zoomcamp"):
            cohort = Cohort.objects.create(slug=f"{slug}-2026", title=f"{slug} 2026")
            campaign = RegistrationCampaign.objects.create(
                slug=slug, title=slug, current_course=cohort
            )
            _confirmed_registration(campaign, self.inviter)
            families.append(cohort.course)
        three, links = measure(families)

        self.assertEqual(one, three)
        self.assertEqual(len(links), 3)
