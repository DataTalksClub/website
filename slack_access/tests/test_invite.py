"""#670: staff approval, the 24-hour DTC invite, and the protected upstream invite."""

import json
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from core.models import AuditEvent, IdempotencyRecord
from courses.models import Cohort, Course, CourseRegistration, Enrollment, RegistrationCampaign
from slack_access import services
from slack_access.invitation_delivery import invite_digest
from slack_access.models import (
    DTC_INVITE_LIFETIME,
    Application,
    Decision,
    InviteDestination,
    Membership,
)

ENV_URL = "https://join.slack.com/t/synthetic-env/shared_invite/env-canary"
STUDIO_URL = "https://join.slack.com/t/synthetic-studio/shared_invite/studio-canary"
REQUEST_PAGE = "/community/slack"
#: What one confirmed click records: the confirmation and the invitation request.
REQUEST_ACTIONS = ("redeem", "request_invite_review")


class Base(TestCase):
    def person(self, name, *, verified=True, staff=False):
        user = get_user_model().objects.create_user(
            username=name, email=f"dev+{name}@dtcdev.click", is_staff=staff
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def grant(self, user, *codenames):
        user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="slack_access", codename__in=codenames
            )
        )

    def setUp(self):
        self.applicant = self.person("invite-applicant")
        self.sponsor_user = self.person("invite-sponsor")
        self.sponsor = Membership.objects.create(user=self.sponsor_user, slack_user_id="UINV0001")
        self.staff = self.person("invite-reviewer", staff=True)
        self.enterContext(override_settings(SLACK_STAFF_APPROVER_EMAIL=self.staff.email))
        self.grant(self.staff, "review_applications", "ban_members")

    def apply(self, user=None, sponsor=True):
        return services.apply(user or self.applicant, sponsor=self.sponsor if sponsor else None)

    def approve(self):
        return services.review(self.staff, self.apply().pk, approve=True)

    def deliveries(self):
        return EmailDelivery.objects.filter(template_key="slack-access")

    def token(self):
        url = self.deliveries().get().context_data["invite_url"]
        return url.rstrip("/").rsplit("/", 1)[1]

    def assertNoSlackLink(self, response, *secrets):
        """No Slack host and no trace of the shared invite link, anywhere in a response.

        The shared Slack invite link is a bearer URL: whoever sees it can join
        and pass it on. The one Slack host a response may name is the sign-in
        provider in the CSP ``form-action`` list, which is checked on its own.
        """

        policy = response.headers.get("Content-Security-Policy", "")
        exposed = "\n".join(
            [
                *(
                    f"{name}: {value}"
                    for name, value in response.items()
                    if name != "Content-Security-Policy"
                ),
                response.content.decode(),
            ]
        )
        for secret in ("slack.com", "shared_invite", *secrets):
            self.assertNotIn(secret, exposed)
        for secret in ("join.slack.com", ".slack.com", "shared_invite", *secrets):
            self.assertNotIn(secret, policy)

    def assertStaysOnSite(self, response, *secrets):
        """A confirmed click: back to the request page, never towards Slack."""

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], REQUEST_PAGE)
        self.assertNoSlackLink(response, *secrets)


class StaffOnlyApprovalTests(Base):
    """Course enrollment and course registrations never approve a Slack request."""

    def test_enrollment_and_registrations_leave_the_request_pending(self):
        course = Course.objects.create(slug="never-course", title="Synthetic course")
        cohort = Cohort.objects.create(course=course, slug="never-cohort", title="Cohort")
        with self.captureOnCommitCallbacks(execute=True):
            Enrollment.objects.create(student=self.applicant, course=cohort)
        campaign = RegistrationCampaign.objects.create(slug="never-campaign", title="Campaign")
        CourseRegistration.objects.create(
            campaign=campaign,
            user=self.applicant,
            email=self.applicant.email,
            email_confirmed=True,
            status=CourseRegistration.Status.APPROVED,
        )
        application = self.apply(sponsor=False)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.approval_source, "")

        # Enrolling after applying, with on-commit work executed, still approves nothing.
        later = Course.objects.create(slug="never-later-course", title="Later course")
        other = Cohort.objects.create(course=later, slug="never-later", title="Later")
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            Enrollment.objects.create(student=self.applicant, course=other)
        # Other apps' on-commit work (e.g. the member-home cache) may run;
        # none of it comes from Slack access.
        self.assertFalse([c for c in callbacks if c.__module__.startswith("slack_access")])
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        self.assertEqual(self.client.get(url).status_code, 200)
        # The removed manual "recheck" action is no longer an approval path.
        self.assertEqual(self.client.post(url, {"action": "recheck_course"}).status_code, 200)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertFalse(Decision.objects.filter(action__startswith="approve").exists())
        self.assertFalse(self.deliveries().exists())

    def test_other_superuser_is_refused_and_the_attempt_is_recorded(self):
        application = self.apply()
        operator = self.person("another-reviewer", staff=True)
        operator.is_superuser = True
        operator.save(update_fields=["is_superuser"])
        self.grant(operator, "review_applications")

        with self.assertRaisesMessage(PermissionDenied, "authorized approver signed in directly"):
            services.review(operator, application.pk, approve=True)

        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.approval_source, "")
        decision = Decision.objects.get(application=application, action="deny_approve_staff")
        self.assertEqual(decision.actor_id, operator.pk)
        self.assertFalse(self.deliveries().exists())

    def test_unverified_owner_address_does_not_authorize_an_operator(self):
        application = self.apply()
        EmailAddress.objects.create(
            user=self.staff, email="unverified-owner@example.test", verified=False
        )
        with override_settings(SLACK_STAFF_APPROVER_EMAIL="unverified-owner@example.test"):
            with self.assertRaisesMessage(
                PermissionDenied, "authorized approver signed in directly"
            ):
                services.review(self.staff, application.pk, approve=True)

        self.assertTrue(
            Decision.objects.filter(
                application=application, actor=self.staff, action="deny_approve_staff"
            ).exists()
        )

    def test_staff_approval_records_its_source(self):
        application = self.approve()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, "staff")
        self.assertEqual(application.approved_by, self.staff)


@override_settings(SLACK_INVITE_URL=ENV_URL)
class DtcInviteTests(Base):
    def test_approval_emails_one_digest_only_invite_valid_for_24_hours(self):
        with self.captureOnCommitCallbacks(execute=False):
            application = self.approve()
        delivery = self.deliveries().get()
        self.assertEqual(delivery.recipient_email, self.applicant.email)
        self.assertEqual(delivery.recipient_user, self.applicant)
        self.assertEqual(delivery.category, "account")
        token = self.token()
        context = delivery.context_data
        self.assertEqual(set(context), {"invite_url", "request_url", "expires_at"})
        self.assertTrue(context["invite_url"].endswith(f"/community/slack/redeem/{token}"))
        self.assertTrue(context["request_url"].endswith("/community/slack"))
        # The upstream Slack destination never enters the message.
        self.assertNotIn("join.slack.com", json.dumps(context))
        self.assertNotIn(token, application.redirect_digest)
        self.assertEqual(len(application.redirect_digest), 64)
        self.assertEqual(
            application.invite_expires_at - application.redirect_issued_at, timedelta(hours=24)
        )
        self.assertEqual(DTC_INVITE_LIFETIME, timedelta(hours=24))
        # A repeated approval is refused before a second invite or email.
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=True)
        self.assertEqual(self.deliveries().count(), 1)

    def test_the_approval_email_asks_for_the_invitation_and_names_no_slack_link(self):
        from community_base.mail.backends.ses_local import render_delivery

        self.approve()
        delivery = self.deliveries().get()
        rendered = render_delivery(delivery, delivery.context_data)
        invite_url = delivery.context_data["invite_url"]
        self.assertIn(f'href="{invite_url}"', rendered.html)
        for text in (rendered.html, rendered.plain_text):
            self.assertIn("Send my Slack invitation", text)
            self.assertIn(
                "Slack then emails the invitation to this address", " ".join(text.split())
            )
            self.assertNotIn("Join DataTalks.Club Slack", text)
            self.assertNotIn("slack.com", text)
            self.assertNotIn("shared_invite", text)

    def test_email_link_get_and_head_never_consume_and_post_stays_on_site_no_store(self):
        self.approve()
        url = reverse("slack-access:redeem", args=[self.token()])
        anonymous = self.client.get(url)
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn("/login", anonymous["Location"])
        self.client.force_login(self.applicant)
        for method in (self.client.get, self.client.head):
            response = method(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
        page = self.client.get(url)
        self.assertContains(page, "Send my Slack invitation")
        self.assertContains(page, self.applicant.email)
        self.assertNotContains(page, "Continue to Slack")
        self.assertNotContains(page, "slack.com")
        application = Application.objects.get(user=self.applicant)
        self.assertIsNone(application.redirect_consumed_at)
        self.assertFalse(Decision.objects.filter(action__in=REQUEST_ACTIONS).exists())
        response = self.client.post(url)
        self.assertStaysOnSite(response, "env-canary")
        self.assertIn("no-store", response["Cache-Control"])
        application.refresh_from_db()
        self.assertIsNotNone(application.redirect_consumed_at)
        self.assertTrue(application.invite_review_requested)
        # Confirming is not joining: until the join is recorded the link still answers.
        self.assertStaysOnSite(self.client.post(url), "env-canary")
        services.observe_join("UINVJOINED", email=self.applicant.email, joined_at=timezone.now())
        replay = self.client.post(url)
        self.assertEqual(replay.status_code, 403)
        self.assertContains(replay, "unavailable, expired or already used", status_code=403)
        self.assertIn("no-store", replay["Cache-Control"])

    def test_redeem_rechecks_identity_approval_ban_and_expiry(self):
        application = self.approve()
        token = self.token()
        url = reverse("slack-access:redeem", args=[token])
        # Another signed-in account cannot use it, and the attempt consumes nothing.
        self.client.force_login(self.sponsor_user)
        self.assertEqual(self.client.post(url).status_code, 403)
        application.refresh_from_db()
        self.assertIsNone(application.redirect_consumed_at)
        self.assertFalse(Decision.objects.filter(action__in=REQUEST_ACTIONS).exists())
        # Unverified email at redemption time.
        addresses = EmailAddress.objects.filter(user=self.applicant)
        addresses.update(verified=False)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, token)
        addresses.update(verified=True)
        # Inactive account.
        get_user_model().objects.filter(pk=self.applicant.pk).update(is_active=False)
        self.applicant.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, token)
        get_user_model().objects.filter(pk=self.applicant.pk).update(is_active=True)
        self.applicant.refresh_from_db()
        # Expired: exactly 24 hours after issue it no longer works.
        issued = application.redirect_issued_at
        with patch("django.utils.timezone.now", return_value=issued + DTC_INVITE_LIFETIME):
            with self.assertRaises(PermissionDenied):
                services.redeem(self.applicant, token)
        with patch(
            "django.utils.timezone.now",
            return_value=issued + DTC_INVITE_LIFETIME - timedelta(seconds=1),
        ):
            self.assertEqual(services.redeem(self.applicant, token), application)
        self.assertEqual(
            list(
                Decision.objects.filter(action__in=REQUEST_ACTIONS).values_list("action", "actor")
            ),
            [("redeem", self.applicant.pk), ("request_invite_review", self.applicant.pk)],
        )

    def test_ban_after_approval_fails_closed(self):
        self.approve()
        token = self.token()
        services.ban(self.staff, self.sponsor.pk)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, token)
        with self.assertRaises(PermissionDenied):
            services.redeem_current(self.applicant)

    def test_confirmation_never_reads_the_upstream_destination(self):
        """The shared Slack link plays no part: missing, invalid or unreadable, the click works.

        Replaces "an unconfigured destination does not consume": there is no
        503 and no destination lookup left to fail.
        """

        application = self.approve()
        token = self.token()
        self.client.force_login(self.applicant)
        with (
            override_settings(SLACK_INVITE_URL="https://evil.invalid/t/x"),
            patch.object(services, "destination", side_effect=AssertionError("destination read")),
            patch.object(
                services, "_resolve_destination", side_effect=AssertionError("destination read")
            ),
        ):
            response = self.client.post(reverse("slack-access:redeem", args=[token]))
            self.assertStaysOnSite(response, "evil.invalid")
            self.assertEqual(services.redeem(self.applicant, token), application)
            self.assertEqual(services.redeem_current(self.applicant), application)
        application.refresh_from_db()
        self.assertIsNotNone(application.redirect_consumed_at)
        self.assertEqual(Decision.objects.filter(action="redeem").count(), 1)
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)

    def test_request_page_confirms_the_same_invite_and_asks_for_the_invitation(self):
        self.approve()
        token = self.token()
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        page = self.client.get(url)
        self.assertContains(page, "Your request is approved")
        self.assertContains(page, "Send my Slack invitation")
        self.assertContains(page, f"<strong>{self.applicant.email}</strong>", html=True)
        self.assertContains(page, 'value="redeem"')
        self.assertNotContains(page, "Request manual addition")
        self.assertNotContains(page, token)
        self.assertNotContains(page, "slack.com")
        response = self.client.post(url, {"action": "redeem"})
        self.assertStaysOnSite(response, "env-canary")
        self.assertIn("no-store", response["Cache-Control"])
        # The request is open: the page confirms it and offers nothing to press.
        page = self.client.get(url)
        self.assertContains(page, "Your Slack invitation is on its way")
        self.assertContains(page, f"<strong>{self.applicant.email}</strong>", html=True)
        self.assertNotContains(page, "Send my Slack invitation")
        self.assertNotContains(page, "Request manual addition")
        self.assertNotContains(page, 'value="redeem"')
        self.assertNotContains(page, 'value="request_invite_review"')
        self.assertNotContains(page, "slack.com")
        # One invite: once the join is recorded the emailed link is used up too.
        services.observe_join("UINVJOINED", email=self.applicant.email, joined_at=timezone.now())
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, token)
        self.assertContains(self.client.get(url), "You have joined Slack")
        self.assertEqual(self.client.post(url, {"action": "redeem"}).status_code, 403)
        with self.assertRaises(PermissionDenied):
            services.reissue(self.applicant)

    def test_expired_invite_can_be_reissued_while_approval_stands(self):
        application = self.approve()
        old = self.token()
        # An active invite is kept: reissue is a harmless no-op.
        services.reissue(self.applicant)
        application.refresh_from_db()
        digest = application.redirect_digest
        self.assertEqual(digest, invite_digest(old))
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=timezone.now() - DTC_INVITE_LIFETIME - timedelta(seconds=1)
        )
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        page = self.client.get(url)
        self.assertContains(page, "Your invitation expired")
        self.assertContains(page, "Get a new invitation")
        self.assertEqual(self.client.post(url, {"action": "redeem"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"action": "reissue"}).status_code, 302)
        application.refresh_from_db()
        self.assertNotEqual(application.redirect_digest, digest)
        self.assertEqual(application.invite_status(), "active")
        # The old emailed token stops working; reissue sends no further email.
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, old)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertTrue(Decision.objects.filter(application=application, action="reissue").exists())
        self.assertStaysOnSite(self.client.post(url, {"action": "redeem"}), "env-canary")
        self.assertTrue(Application.objects.get(pk=application.pk).invite_review_requested)

    def test_reissue_requires_a_standing_approval(self):
        application = self.apply()
        with self.assertRaises(PermissionDenied):
            services.reissue(self.applicant)
        services.review(self.staff, application.pk, approve=False)
        with self.assertRaises(PermissionDenied):
            services.reissue(self.applicant)
        self.assertFalse(self.deliveries().exists())

    def test_legacy_approval_without_an_invite_offers_one(self):
        application = self.apply()
        Application.objects.filter(pk=application.pk).update(
            state=Application.State.APPROVED, approval_source="course"
        )
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        self.assertContains(self.client.get(url), "Get my invitation")
        self.client.post(url, {"action": "reissue"})
        self.assertStaysOnSite(self.client.post(url, {"action": "redeem"}), "env-canary")
        self.assertTrue(Application.objects.get(pk=application.pk).invite_review_requested)


@override_settings(SLACK_INVITE_URL=ENV_URL)
class ProtectedDestinationTests(Base):
    def setUp(self):
        super().setUp()
        self.operator = self.person("invite-operator", staff=True)
        self.grant(self.operator, "manage_invite_destination")
        self.operator.user_permissions.add(
            Permission.objects.get(content_type__app_label="core", codename="access_studio")
        )
        self.studio = authenticated_studio_client(self.operator)

    def rotate(self, value, key="synthetic-rotate-1"):
        return self.studio.post(
            reverse("studio:slack-destination-rotate"),
            {"invite_url": value, "idempotency_key": key},
        )

    def test_studio_value_wins_and_the_environment_is_only_a_fallback(self):
        self.assertEqual(services.destination(), ENV_URL)
        self.assertEqual(services.destination_status()["source"], "environment")
        response = self.rotate(STUDIO_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The Slack invite link was saved.")
        self.assertEqual(services.destination(), STUDIO_URL)
        with override_settings(SLACK_INVITE_URL=""):
            self.assertEqual(services.destination(), STUDIO_URL)
        stored = InviteDestination.objects.get()
        self.assertNotIn("studio-canary", stored.ciphertext)
        self.assertEqual(stored.rotated_by, self.operator)
        self.assertNotIn("studio-canary", str(stored))

    def test_value_is_never_rendered_audited_or_replayed(self):
        self.rotate(STUDIO_URL)
        page = self.studio.get(reverse("studio:slack-destination"))
        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(page, "Configured in Studio")
        self.assertContains(page, f"user #{self.operator.pk}")
        for body in (page.content.decode(), self.rotate(STUDIO_URL).content.decode()):
            self.assertNotIn("studio-canary", body)
            self.assertNotIn("synthetic-studio", body)
        audits = AuditEvent.objects.filter(action="slack.destination.rotate")
        self.assertEqual(audits.count(), 1)
        self.assertEqual(audits.get().actor, self.operator)
        everything = json.dumps(
            [
                list(AuditEvent.objects.values()),
                list(IdempotencyRecord.objects.values("result", "request_hash")),
            ],
            default=str,
        )
        self.assertNotIn("studio-canary", everything)
        self.assertNotIn("synthetic-studio", everything)

    def test_invalid_values_are_refused_without_echo(self):
        for value in (
            "http://join.slack.com/t/x",
            "https://evil.invalid/t/x",
            "https://user:pw@join.slack.com/t/x",
            "https://join.slack.com/other",
            "https://join.slack.com/t/x#frag",
            "",
        ):
            with self.subTest(value=value):
                response = self.rotate(value, key=f"bad-{len(value)}-{value[-3:]}")
                self.assertEqual(response.status_code, 400)
                if value:
                    self.assertNotContains(response, value, status_code=400)
        self.assertFalse(InviteDestination.objects.exists())

    def test_unreadable_studio_value_fails_closed_without_env_fallback(self):
        self.rotate(STUDIO_URL)
        with override_settings(SECRET_KEY="a-different-synthetic-secret-key-for-this-test-only"):
            with self.assertRaises(ValueError):
                services.destination()
            self.assertEqual(services.destination_status()["source"], "unreadable")

    def test_explicit_permission_and_studio_session_are_required(self):
        reviewer = self.person("invite-reviewer-only", staff=True)
        self.grant(reviewer, "review_applications", "ban_members")
        reviewer.user_permissions.add(
            Permission.objects.get(content_type__app_label="core", codename="access_studio")
        )
        client = authenticated_studio_client(reviewer)
        self.assertEqual(client.get(reverse("studio:slack-destination")).status_code, 403)
        self.assertEqual(
            client.post(
                reverse("studio:slack-destination-rotate"),
                {"invite_url": STUDIO_URL, "idempotency_key": "denied"},
            ).status_code,
            403,
        )
        get_user_model().objects.filter(pk=self.operator.pk).update(is_staff=False)
        self.assertEqual(self.studio.get(reverse("studio:slack-destination")).status_code, 403)
        self.client.force_login(self.applicant)
        self.assertNotEqual(self.client.get(reverse("studio:slack-destination")).status_code, 200)
        self.assertFalse(InviteDestination.objects.exists())
        with self.assertRaises(PermissionDenied):
            services.reviewer(self.applicant, permission=services.DESTINATION_PERMISSION)


class SlackPromiseCopyTests(TestCase):
    """Course and registration copy must not promise Slack access on registration (#670).

    Slack is a separate request a staff member approves, so any course or
    registration template text that offers a Slack channel, workspace, access or
    invite must say it follows a Slack request; none may say registering opens it.
    """

    SLACK_OFFER = re.compile(r"slack[\w ]{0,20}\b(channel|workspace|access|invit\w*)\b", re.I)
    CONDITION = re.compile(r"\b(request|approv\w*)\b", re.I)

    def text_nodes(self):
        root = Path(__file__).resolve().parents[2] / "courses" / "templates" / "courses"
        for path in sorted(root.glob("*.html")):
            source = path.read_text(encoding="utf-8")
            source = re.sub(r"{%\s*comment\s*%}.*?{%\s*endcomment\s*%}", " ", source, flags=re.S)
            source = re.sub(r"{#.*?#}", " ", source, flags=re.S)
            for node in re.split(r"<[^>]*>", source):
                text = " ".join(node.split())
                if text:
                    yield path.name, text

    def test_course_templates_describe_slack_as_a_later_request(self):
        nodes = list(self.text_nodes())
        self.assertTrue(any("slack" in text.lower() for _, text in nodes))
        for name, text in nodes:
            with self.subTest(template=name, text=text):
                self.assertNotRegex(text, re.compile(r"opens? the (cohort )?slack", re.I))
                if self.SLACK_OFFER.search(text):
                    self.assertRegex(text, self.CONDITION)


class ApplicationPageStateTests(Base):
    def page(self):
        self.client.force_login(self.applicant)
        return self.client.get(reverse("slack-access:application"))

    def test_pending_without_vouch_asks_for_one(self):
        self.apply(sponsor=False)
        page = self.page()
        # The request page names the methods; the link is on the vouch page (#670).
        self.assertContains(page, "Ask a member to vouch")
        self.assertNotContains(page, "/community/slack/vouch/")
        self.assertNotContains(page, "A member has vouched for you")
        # The vouch method's page: the consent form, then the link itself.
        from slack_access import request_details

        request_details.save_profile(self.applicant, {"about_me": "Studies data"})
        vouch_page = self.client.get(reverse("slack-access:join-vouch"))
        self.assertContains(vouch_page, 'name="public_profile_consent"')
        self.assertEqual(
            self.client.post(
                reverse("slack-access:join-vouch"), {"public_profile_consent": "on"}
            ).status_code,
            302,
        )
        self.assertContains(
            self.client.get(reverse("slack-access:join-vouch")), "/community/slack/vouch/"
        )

    def test_pending_with_vouch_shows_only_the_vouch_message(self):
        self.apply()
        page = self.page()
        self.assertContains(page, "A member has vouched for you")
        self.assertNotContains(page, "Option 1: ask a member to vouch for you")
        self.assertNotContains(page, "/community/slack/vouch/")

    @override_settings(SITE_CONTACT_EMAIL="dev+contact@dtcdev.click")
    def test_used_and_declined_link_the_contact_address(self):
        application = self.apply()
        services.review(self.staff, application.pk, approve=False)
        self.assertContains(self.page(), 'href="mailto:dev+contact@dtcdev.click"')
        Application.objects.filter(pk=application.pk).update(
            state=Application.State.APPROVED, redirect_consumed_at=timezone.now()
        )
        page = self.page()
        self.assertContains(page, "We have not seen you join Slack.")
        self.assertContains(page, 'href="mailto:dev+contact@dtcdev.click"')

    def test_an_invite_opened_before_this_flow_can_ask_for_the_invitation(self):
        """Legacy: opened under the old redirect, so consumed with no request yet."""

        application = self.apply()
        Application.objects.filter(pk=application.pk).update(
            state=Application.State.APPROVED, redirect_consumed_at=timezone.now()
        )
        page = self.page()
        self.assertContains(page, "Send my Slack invitation")
        self.assertContains(page, f"<strong>{self.applicant.email}</strong>", html=True)
        self.assertContains(page, 'value="request_invite_review"')
        self.assertNotContains(page, 'value="redeem"')
        self.assertNotContains(page, "Request manual addition")
        self.assertNotContains(page, "Your Slack invitation is on its way")
        url = reverse("slack-access:application")
        self.assertEqual(
            self.client.post(url, {"action": "request_invite_review"}).status_code, 302
        )
        page = self.client.get(url)
        self.assertContains(page, "Your Slack invitation is on its way")
        self.assertNotContains(page, "Send my Slack invitation")
        self.assertNotContains(page, 'value="request_invite_review"')
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)
        self.assertFalse(Decision.objects.filter(action="redeem").exists())
