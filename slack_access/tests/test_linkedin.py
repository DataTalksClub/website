"""#670: the LinkedIn ownership route, vouch accountability copy and moderation polish."""

import json
import re
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from accounts.studio_test_support import authenticated_studio_client
from core.models import AuditEvent, IdempotencyRecord
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access import services
from slack_access.forms import VOUCH_WARNING, linkedin_post_lines
from slack_access.models import (
    Application,
    Decision,
    InvitationEdge,
    LinkedInEvidence,
    Membership,
    RosterMember,
)
from slack_access.schemas import LINKEDIN_AUTHOR_CHECK, slack_schemas

POST = "https://www.linkedin.com/posts/synthetic-person_dtc-activity-7100000000000000000-abcd"
PROFILE = "https://www.linkedin.com/in/synthetic-person/"
CODE = re.compile(r"DTC-[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{6}\Z")


@override_settings(SLACK_INVITE_URL="https://join.slack.com/t/synthetic/shared_invite/test")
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
        self.applicant = self.person("li-applicant")
        self.staff = self.person("li-reviewer", staff=True)
        self.grant(self.staff, "review_applications")

    def apply(self, user=None):
        return services.apply(user or self.applicant)

    def submitted(self, user=None):
        application = self.apply(user)
        services.submit_linkedin(
            user or self.applicant, profile_url=PROFILE + "?trk=x", post_url=POST
        )
        return application

    def page(self, user=None):
        # The LinkedIn route lives on the method's own page (#670).
        self.client.force_login(user or self.applicant)
        return self.client.get(reverse("slack-access:join-linkedin"))


class CodeTests(Base):
    def test_each_request_gets_its_own_short_unique_code(self):
        first = self.apply()
        second = self.apply(self.person("li-other"))
        codes = [first.linkedin_evidence.code, second.linkedin_evidence.code]
        for code in codes:
            self.assertRegex(code, CODE)
        self.assertNotEqual(*codes)
        # Resuming the request keeps the same row and code.
        self.assertEqual(self.apply().linkedin_evidence.code, codes[0])
        self.assertEqual(LinkedInEvidence.objects.count(), 2)

    def test_codes_are_random_not_derived_from_the_row_id(self):
        # The id-derived code leaked how many applications exist: the next
        # code was a fixed step from the last.  A random code has no relation
        # to the id, and repeated mints for the same id differ.
        codes = {services._new_code() for _ in range(2000)}
        self.assertEqual(len(codes), 2000)
        self.assertTrue(all(CODE.fullmatch(code) for code in codes))
        self.assertFalse(hasattr(services, "_code_for"))

    def test_a_code_another_request_holds_is_never_reused(self):
        taken = self.apply().linkedin_evidence.code
        fresh = "DTC-ZZZZZZ" if taken != "DTC-ZZZZZZ" else "DTC-YYYYYY"
        draws = iter(taken[4:] + fresh[4:])
        with patch.object(services.secrets, "choice", lambda alphabet: next(draws)):
            self.assertEqual(services._new_code(), fresh)

    def test_the_code_column_is_unique_in_the_database(self):
        first = self.apply()
        second = self.apply(self.person("li-unique"))
        with self.assertRaises(IntegrityError), transaction.atomic():
            LinkedInEvidence.objects.filter(application=second).update(
                code=first.linkedin_evidence.code
            )

    def test_a_stored_code_is_kept_exactly_as_shown(self):
        # A request that already showed a code (any earlier scheme) keeps it,
        # case and all, on every later read and resubmission.
        application = Application.objects.create(user=self.applicant)
        LinkedInEvidence.objects.create(application=application, code="DTC-Ab3kQ9")
        self.assertEqual(services.linkedin_code(self.applicant).code, "DTC-Ab3kQ9")
        services.submit_linkedin(self.applicant, post_url=POST)
        self.assertEqual(LinkedInEvidence.objects.get(application=application).code, "DTC-Ab3kQ9")
        self.assertContains(self.page(), "DTC-Ab3kQ9")

    def test_code_has_no_look_alikes_and_is_shown_verbatim_to_applicant_and_reviewer(self):
        self.assertFalse(set(services._CODE_ALPHABET) & set("0O1lIi"))
        application = self.apply()
        code = application.linkedin_evidence.code
        self.assertContains(self.page(), f"Verification code {code}")
        services.submit_linkedin(self.applicant, profile_url=PROFILE, post_url=POST)
        reviewer = authenticated_studio_client(self.staff).get(reverse("studio:slack-review"))
        self.assertContains(reviewer, f"<code>{code}</code>")
        self.assertContains(
            reviewer,
            f"The post matches the approved template, with the request code {code} "
            "on the final line.",
        )

    def test_an_older_request_gets_a_code_only_by_post(self):
        application = Application.objects.create(user=self.applicant)
        page = self.page()
        self.assertContains(page, "Get my verification code")
        self.assertFalse(LinkedInEvidence.objects.exists())  # GET never mints.
        self.client.post(reverse("slack-access:application"), {"action": "linkedin_code"})
        self.assertRegex(LinkedInEvidence.objects.get(application=application).code, CODE)

    def test_the_page_shows_the_exact_template_with_the_code_on_the_final_line(self):
        code = self.apply().linkedin_evidence.code
        page = self.page()
        body = page.content.decode()
        lines = (
            "I'm applying to join the @DataTalksClub Slack to "
            "[say what you want to learn or discuss].",
            "Join the community at https://datatalks.club/slack",
            f"Verification code {code}",
        )
        self.assertEqual(linkedin_post_lines(code), lines)
        start = body.index("<blockquote data-linkedin-post>")
        quote = body[start : body.index("</blockquote>", start)]
        # One paragraph, the owner's blank line between lines, the code last.
        match = re.search(r"<p>(.*?)</p>", quote)
        assert match is not None
        paragraph = match.group(1)
        self.assertEqual(paragraph.split("<br><br>"), [escape(line) for line in lines])
        for instruction in (
            "select the DataTalksClub company page from LinkedIn&#x27;s suggestions",
            "Set the audience to Anyone.",
            "Publish it from your own LinkedIn profile",
            "Paste the link to the published post below.",
            "The community team reviews applications once a day.",
            "Leave the post public until your request is approved; you may delete it after that.",
        ):
            self.assertContains(page, instruction.replace("&#x27;", "'"))
        self.assertContains(page, "Don't include your email address or anything private")
        self.assertNotContains(page, "airtable")
        # The questionnaire intro belongs to the page before a request exists.
        self.assertNotContains(page, "Tell us about yourself to request access")


class UrlValidationTests(Base):
    def test_accepts_linkedin_https_post_and_profile_urls_and_drops_tracking(self):
        for value in (
            POST,
            "https://linkedin.com/feed/update/urn:li:activity:7100000000000000000/",
            "https://uk.linkedin.com/posts/synthetic_abc",
        ):
            with self.subTest(value=value):
                self.assertTrue(services.clean_linkedin_url(value, kind="post"))
        self.assertEqual(
            services.clean_linkedin_url(PROFILE + "?trk=public#about", kind="profile"), PROFILE
        )

    def test_rejects_other_hosts_schemes_paths_and_credentials(self):
        for value, kind in (
            ("http://www.linkedin.com/posts/synthetic_abc", "post"),
            ("https://linkedin.com.example.invalid/posts/synthetic_abc", "post"),
            ("https://www.linkedin.com/company/datatalks-club/", "post"),
            ("https://www.linkedin.com/in/synthetic-person/", "post"),
            ("https://www.linkedin.com/posts/synthetic_abc", "profile"),
            ("https://user:pass@www.linkedin.com/in/synthetic-person/", "profile"),
            ("https://www.linkedin.com:8443/in/synthetic-person/", "profile"),
            ("javascript:alert(1)", "profile"),
            ("", "profile"),
            ("https://www.linkedin.com/in/" + "a" * 600, "profile"),
        ):
            with self.subTest(value=value, kind=kind), self.assertRaises(ValueError):
                services.clean_linkedin_url(value, kind=kind)

    def test_only_the_post_url_is_required(self):
        self.apply()
        self.client.force_login(self.applicant)
        missing = self.client.post(
            reverse("slack-access:application"), {"action": "linkedin", "profile_url": PROFILE}
        )
        self.assertContains(missing, "This field is required.")
        response = self.client.post(
            reverse("slack-access:application"), {"action": "linkedin", "post_url": POST}
        )
        self.assertEqual(response.status_code, 302)
        evidence = LinkedInEvidence.objects.get()
        self.assertEqual((evidence.status, evidence.profile_url), ("submitted", ""))
        reviewer = authenticated_studio_client(self.staff).get(reverse("studio:slack-review"))
        self.assertContains(reviewer, "None given: use the post's author")

    def test_the_page_reports_invalid_urls_and_stores_nothing(self):
        self.apply()
        self.client.force_login(self.applicant)
        response = self.client.post(
            reverse("slack-access:application"),
            {
                "action": "linkedin",
                "post_url": "https://example.invalid/post",
                "profile_url": PROFILE,
            },
        )
        self.assertContains(response, "Enter a valid LinkedIn post URL")
        self.assertEqual(LinkedInEvidence.objects.get().status, LinkedInEvidence.Status.AWAITING)


class SubmitAndReviewTests(Base):
    def test_submission_through_the_page_waits_for_review(self):
        self.apply()
        self.client.force_login(self.applicant)
        response = self.client.post(
            reverse("slack-access:application"),
            {"action": "linkedin", "post_url": POST + "?utm_source=share", "profile_url": PROFILE},
        )
        self.assertEqual(response.status_code, 302)
        evidence = LinkedInEvidence.objects.get()
        self.assertEqual(evidence.status, "submitted")
        self.assertEqual(evidence.post_url, POST)
        self.assertContains(self.page(), "Your LinkedIn post is awaiting review")
        # A repeated identical submission appends no second decision.
        services.submit_linkedin(self.applicant, profile_url=PROFILE, post_url=POST)
        self.assertEqual(Decision.objects.filter(action="linkedin_submit").count(), 1)

    def test_review_needs_permission_submitted_evidence_and_a_full_checklist(self):
        application = self.apply()
        with self.assertRaises(PermissionDenied):
            services.review_linkedin(self.staff, application.pk, outcome="verify", confirmed=True)
        services.submit_linkedin(self.applicant, profile_url=PROFILE, post_url=POST)
        unprivileged = self.person("li-plain-staff", staff=True)
        for actor in (self.applicant, unprivileged):
            with self.subTest(actor=actor.username), self.assertRaises(PermissionDenied):
                services.review_linkedin(actor, application.pk, outcome="verify", confirmed=True)
        with self.assertRaises(ValueError):
            services.review_linkedin(self.staff, application.pk, outcome="verify")
        with self.assertRaises(ValueError):
            services.review_linkedin(self.staff, application.pk, outcome="mismatch", issue="x")
        evidence = services.review_linkedin(
            self.staff, application.pk, outcome="verify", confirmed=True
        )
        self.assertEqual(evidence.status, "verified")
        self.assertEqual(evidence.reviewed_by, self.staff)
        self.assertIsNotNone(evidence.reviewed_at)
        # Verified evidence cannot be swapped by the applicant.
        with self.assertRaises(PermissionDenied):
            services.submit_linkedin(self.applicant, profile_url=PROFILE, post_url=POST + "x")

    def test_mismatch_stays_in_review_with_a_reason_and_a_resubmit_path(self):
        application = self.submitted()
        for issue, guidance in (
            ("missing", "Check that the link opens your published post"),
            ("private", "Set the post's audience to Anyone"),
            ("mismatched", "Publish the post from your verified profile"),
            ("unverified", "Complete LinkedIn identity verification"),
        ):
            with self.subTest(issue=issue):
                LinkedInEvidence.objects.update(status="submitted", issue="")
                services.review_linkedin(
                    self.staff, application.pk, outcome="mismatch", issue=issue
                )
                application.refresh_from_db()
                self.assertEqual(application.state, Application.State.PENDING)
                page = self.page()
                self.assertContains(page, "Your LinkedIn post needs another look")
                self.assertIn(guidance, page.content.decode())
                self.assertContains(page, "Submit again")
                # The earlier links are offered for correction.
                self.assertContains(page, POST)
        services.submit_linkedin(self.applicant, profile_url=PROFILE, post_url=POST + "-2")
        evidence = LinkedInEvidence.objects.get()
        self.assertEqual((evidence.status, evidence.issue), ("submitted", ""))
        self.assertIsNone(evidence.reviewed_by)

    def test_unverified_reason_keeps_the_request_pending_and_names_both_ways_forward(self):
        # A public, matching post whose author's profile shows no LinkedIn
        # identity verification. A work-email verification alone does not count.
        application = self.submitted()
        self.assertEqual(
            list(LinkedInEvidence.Issue.values),
            ["missing", "private", "mismatched", "unverified"],
        )
        issue = slack_schemas()["SlackLinkedInReviewRequest"]["properties"]["issue"]
        self.assertEqual(issue["enum"], ["", *LinkedInEvidence.Issue.values])
        services.review_linkedin(self.staff, application.pk, outcome="mismatch", issue="unverified")
        application.refresh_from_db()
        evidence = application.linkedin_evidence
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertIsNone(application.sponsor_id)
        self.assertEqual(application.approval_source, "")
        self.assertIsNone(application.approved_at)
        self.assertEqual((evidence.status, evidence.issue), ("mismatched", "unverified"))
        self.assertEqual(evidence.reviewed_by, self.staff)
        self.assertIsNotNone(evidence.reviewed_at)
        # The same decision trail as every other correction reason.
        self.assertEqual(
            list(Decision.objects.filter(application=application).values_list("action", flat=True)),
            ["apply", "linkedin_submit", "linkedin_mismatch"],
        )
        # A correction queues one decision email and leaves access pending.
        self.assertEqual(application.redirect_digest, "")
        self.assertEqual(EmailDelivery.objects.get().template_key, "slack-application-decision")

        body = self.page().content.decode()
        self.assertIn(
            "Your LinkedIn post needs another look: "
            "your profile does not show identity verification",
            body,
        )
        for sentence in (
            "A work-email verification alone does not count.",
            "Complete LinkedIn identity verification, which checks a government-issued ID, "
            "then submit the post again.",
            "Or ask a Slack member to vouch for you.",
        ):
            self.assertIn(sentence, body)
        # The vouch method stays one navigation away, and the resubmission
        # form is on the same page.
        self.assertIn("Ask a member to vouch", body)
        self.assertContains(self.page(), "Submit again")

    def test_approval_needs_a_vouch_or_verified_evidence(self):
        application = self.submitted()
        with self.assertRaisesMessage(PermissionDenied, "verified LinkedIn evidence"):
            services.review(self.staff, application.pk, approve=True)
        services.review_linkedin(self.staff, application.pk, outcome="verify", confirmed=True)
        approved = services.review(self.staff, application.pk, approve=True)
        self.assertEqual(approved.state, Application.State.APPROVED)
        self.assertEqual(approved.approval_source, "linkedin")
        self.assertIsNone(approved.sponsor_id)
        self.assertTrue(Decision.objects.filter(action="approve_linkedin").exists())
        # The same approval email and 24h DTC invite as the vouch route.
        self.assertEqual(
            EmailDelivery.objects.filter(
                template_key="slack-access", recipient_user=self.applicant
            ).count(),
            1,
        )
        self.assertEqual(approved.invite_status(), "active")
        # A confirmed join of a LinkedIn approval records no invitation edge.
        services.observe_join("ULINKED01", email=self.applicant.email, joined_at=timezone.now())
        member = Membership.objects.get(slack_user_id="ULINKED01")
        self.assertEqual(member.user, self.applicant)
        self.assertIsNone(member.sponsor_id)
        self.assertFalse(InvitationEdge.objects.exists())


class VouchCopyTests(Base):
    def test_vouch_page_explains_shared_suspension_before_the_confirmation(self):
        application = self.apply()
        voucher = self.person("li-voucher")
        Membership.objects.create(user=voucher, slack_user_id="ULIVOUCH1")
        self.client.force_login(voucher)
        body = self.client.get(
            reverse("slack-access:vouch", args=[application.vouch_key])
        ).content.decode()
        self.assertIn(
            "If someone you vouch for is confirmed to be a spammer, "
            "both accounts can be suspended.",
            VOUCH_WARNING,
        )
        self.assertIn("If you haven't met them, look at their public profile", VOUCH_WARNING)
        self.assertLess(body.index(escape(VOUCH_WARNING)), body.index("Confirm my vouch"))
        self.assertIn('name="csrfmiddlewaretoken"', body)
        self.assertIn('name="acknowledge"', body)

    def test_a_suspended_or_deactivated_member_cannot_vouch(self):
        application = self.apply()
        banned = self.person("li-banned")
        Membership.objects.create(user=banned, slack_user_id="ULIBAN001", banned_at=timezone.now())
        deactivated = self.person("li-deactivated")
        member = Membership.objects.create(user=deactivated, slack_user_id="ULIDEAC01")
        RosterMember.objects.create(
            workspace_id="TSYNTH",
            slack_user_id="ULIDEAC01",
            membership=member,
            slack_state=RosterMember.SlackState.DEACTIVATED,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )
        for user in (banned, deactivated):
            with self.subTest(user=user.username), self.assertRaises(PermissionDenied):
                services.vouch(user, application.vouch_key)


class StudioAndApiTests(Base):
    def setUp(self):
        super().setUp()
        self.studio = authenticated_studio_client(self.staff)

    def studio_review(self, application, **fields):
        return self.studio.post(
            reverse("studio:slack-linkedin-review"),
            {
                "application_id": str(application.public_id),
                "expected_status": "submitted",
                "idempotency_key": "li-studio",
                **fields,
            },
        )

    def test_review_queue_shows_the_evidence_and_the_checklist(self):
        application = self.submitted()
        page = self.studio.get(reverse("studio:slack-review"))
        self.assertContains(page, "LinkedIn ownership evidence")
        self.assertContains(page, application.linkedin_evidence.code)
        self.assertContains(page, POST)
        self.assertContains(page, PROFILE)
        for item in (
            "Open the post, then its author's profile.",
            "The post is public.",
            LINKEDIN_AUTHOR_CHECK,
            "The profile displays LinkedIn identity verification.",
            "The post matches the approved template, with the request code",
        ):
            self.assertIn(item, page.content.decode())
        self.assertContains(page, "Verify evidence")
        self.assertContains(page, "Mark mismatched")
        # No route is satisfied yet, so approval is not offered.
        self.assertContains(page, "Approval needs a member vouch or verified LinkedIn evidence.")
        self.assertNotContains(page, 'value="approve"')

    def test_the_author_check_is_never_a_self_comparison(self):
        # The profile URL is optional, so the item names the applicant, not
        # "the profile claimed"; Studio and the admin API say the same thing.
        application = self.apply()
        services.submit_linkedin(self.applicant, post_url=POST)
        body = self.studio.get(reverse("studio:slack-review")).content.decode()
        self.assertIn(LINKEDIN_AUTHOR_CHECK, body)
        self.assertNotIn("The author is the profile claimed", body)
        self.assertIn(application.linkedin_evidence.code, body)
        checklist = slack_schemas()["SlackLinkedInReviewRequest"]["properties"]["checklist"]
        self.assertEqual(
            checklist["properties"]["author_is_claimed_profile"]["description"],
            LINKEDIN_AUTHOR_CHECK,
        )
        self.assertEqual(checklist["required"], list(services.LINKEDIN_CHECKLIST))
        self.assertEqual(len(services.LINKEDIN_CHECKLIST), 4)

    def test_review_queue_separates_each_application(self):
        self.submitted()
        self.apply(self.person("li-second"))
        page = self.studio.get(reverse("studio:slack-review"))
        body = page.content.decode()
        self.assertEqual(body.count('<div class="row-list">'), 1)
        self.assertEqual(body.count('class="list-row"'), 2)

    def test_studio_verify_needs_every_checklist_item(self):
        application = self.submitted()
        partial = self.studio_review(application, outcome="verify", check_post_public="on")
        self.assertEqual(partial.status_code, 400)
        self.assertEqual(LinkedInEvidence.objects.get().status, "submitted")
        done = self.studio_review(
            application,
            outcome="verify",
            check_post_public="on",
            check_author_is_claimed_profile="on",
            check_profile_identity_verified="on",
            check_post_matches_template_and_code="on",
            idempotency_key="li-studio-2",
        )
        self.assertEqual(done.status_code, 302)
        self.assertEqual(LinkedInEvidence.objects.get().status, "verified")
        page = self.studio.get(reverse("studio:slack-review"))
        self.assertContains(page, 'value="approve"')

    def test_studio_mismatch_and_permission(self):
        application = self.submitted()
        done = self.studio_review(application, outcome="mismatch", issue="private")
        self.assertEqual(done.status_code, 302)
        evidence = LinkedInEvidence.objects.get()
        self.assertEqual((evidence.status, evidence.issue), ("mismatched", "private"))
        outsider = self.person("li-outsider", staff=True)
        response = authenticated_studio_client(outsider).post(
            reverse("studio:slack-linkedin-review"),
            {
                "application_id": str(application.public_id),
                "expected_status": "submitted",
                "outcome": "mismatch",
                "issue": "missing",
                "idempotency_key": "li-outsider",
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_studio_rereview_sends_correction_only_when_issue_changes(self):
        application = self.submitted()
        services.review_linkedin(self.staff, application.pk, outcome="mismatch", issue="private")
        page = self.studio.get(reverse("studio:slack-review"))
        self.assertContains(page, 'name="expected_status" value="mismatched"', count=2)
        self.assertContains(page, "Verify evidence")
        self.assertContains(page, "Mark mismatched")
        corrections = EmailDelivery.objects.filter(
            recipient_user=self.applicant, template_key="slack-application-decision"
        )
        for issue, expected_count in (("private", 1), ("missing", 2)):
            with self.subTest(issue=issue):
                result = self.studio_review(
                    application,
                    outcome="mismatch",
                    issue=issue,
                    expected_status="mismatched",
                    idempotency_key=f"rereview-{issue}",
                )
                self.assertEqual(result.status_code, 302)
                self.assertEqual(LinkedInEvidence.objects.get().issue, issue)
                self.assertEqual(corrections.count(), expected_count)
        self.assertEqual(
            Decision.objects.filter(application=application, action="linkedin_mismatch").count(),
            3,
        )

    def test_studio_offers_the_unverified_reason_and_keeps_the_request_pending(self):
        application = self.submitted()
        page = self.studio.get(reverse("studio:slack-review"))
        # Short enough that a closed select shows the whole reason on a phone.
        self.assertContains(
            page, '<option value="unverified">No LinkedIn identity verification</option>'
        )
        self.assertContains(page, "A work-email verification alone does not count.")
        # The reasons stay mutually exclusive: verification has its own.
        self.assertNotIn(
            "The author, verification, template or code does not match", page.content.decode()
        )
        self.assertContains(page, "Mark mismatched")
        done = self.studio_review(
            application, outcome="mismatch", issue="unverified", idempotency_key="li-unverified"
        )
        self.assertEqual(done.status_code, 302)
        evidence = LinkedInEvidence.objects.get()
        self.assertEqual((evidence.status, evidence.issue), ("mismatched", "unverified"))
        self.assertEqual(evidence.reviewed_by, self.staff)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertTrue(
            AuditEvent.objects.filter(
                action="slack.applications.linkedin_review",
                outcome=AuditEvent.Outcome.SUCCEEDED,
            ).exists()
        )
        self.assertEqual(EmailDelivery.objects.get().template_key, "slack-application-decision")
        # The queue shows the previous reason.
        self.assertContains(
            self.studio.get(reverse("studio:slack-review")),
            "Marked mismatched (unverified)",
        )

    def api_token(self):
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic LinkedIn reviewer",
            identity_snapshot="service:synthetic-linkedin-reviewer",
        )
        principal.permissions.add(
            Permission.objects.get(
                content_type__app_label="slack_access", codename="review_applications"
            )
        )
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=["slack.applications.list", "slack.applications.linkedin_review"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        return principal, token.raw

    def test_api_lists_a_request_without_a_code(self):
        application = Application.objects.create(user=self.applicant)
        _, token = self.api_token()
        response = self.client.get(
            "/api/v1/admin/slack/applications", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertEqual(response.status_code, 200)
        row = response.json()["applications"][0]
        self.assertEqual(row["id"], str(application.public_id))
        self.assertEqual(row["email"], self.applicant.email)
        self.assertIsNone(row["application_code"])

    @patch("management_auth.rate_limits.READ_RATE_LIMIT", 2)
    def test_api_pages_review_evidence_with_one_read_unit_per_page(self):
        submitted = self.submitted()
        sponsor = Membership.objects.create(slack_user_id="ULIBATCH01")
        for index in range(50):
            user = self.person(f"li-batch-{index}")
            vouched = Application.objects.create(user=user, sponsor=sponsor)
        _, token = self.api_token()
        path = "/api/v1/admin/slack/applications"
        headers = {"Authorization": f"Bearer {token}"}

        first = self.client.get(
            path, headers=headers, query_params={"state": "pending", "limit": 50}
        )
        self.assertEqual(first.status_code, 200)
        page = first.json()
        self.assertEqual(len(page["applications"]), 50)
        row = page["applications"][0]
        self.assertEqual(row["id"], str(submitted.public_id))
        self.assertEqual(row["user_id"], submitted.user_id)
        self.assertEqual(row["email"], self.applicant.email)
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["application_code"], submitted.linkedin_evidence.code)
        self.assertEqual(row["linkedin"]["status"], "submitted")
        self.assertEqual(row["linkedin"]["profile_url"], PROFILE)
        self.assertEqual(row["linkedin"]["post_url"], POST)

        second = self.client.get(
            path,
            headers=headers,
            query_params={"state": "pending", "limit": 50, "after": str(page["next_after"])},
        )
        self.assertEqual(second.status_code, 200)
        last_page = second.json()
        self.assertIsNone(last_page["next_after"])
        self.assertEqual(len(last_page["applications"]), 1)
        row = last_page["applications"][0]
        self.assertEqual(row["id"], str(vouched.public_id))
        self.assertEqual(row["sponsor_id"], str(sponsor.public_id))
        self.assertEqual(row["state"], "pending")
        self.assertIsNone(row["linkedin"])

    def test_api_lists_evidence_and_reviews_with_audit_replay_and_stale_state(self):
        application = self.submitted()
        principal, token = self.api_token()
        auth: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        listed = self.client.get("/api/v1/admin/slack/applications", **auth).json()
        row = listed["applications"][0]
        self.assertEqual(row["email"], application.user.email)
        self.assertEqual(row["application_code"], application.linkedin_evidence.code)
        self.assertEqual(row["linkedin"]["status"], "submitted")
        self.assertEqual(row["linkedin"]["post_url"], POST)
        audit = AuditEvent.objects.get(action="slack.applications.list")
        self.assertEqual(audit.metadata, {"row_count": 1})
        path = f"/api/v1/admin/slack/applications/{application.public_id}/linkedin-review"

        def post(payload, key):
            return self.client.post(
                path,
                data=json.dumps(payload),
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY=key,
                **auth,
            )

        checklist = dict.fromkeys(services.LINKEDIN_CHECKLIST, True)
        verify = {"outcome": "verify", "checklist": checklist, "expected_status": "submitted"}
        failing = {**checklist, "profile_identity_verified": False}
        self.assertEqual(post({**verify, "checklist": failing}, "li-api-0").status_code, 400)
        partial = {"post_public": True}
        self.assertEqual(post({**verify, "checklist": partial}, "li-api-00").status_code, 400)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            first = post(verify, "li-api-1")
        # Only the outer idempotency transaction may create a savepoint.
        self.assertLessEqual(sum(q["sql"].startswith("SAVEPOINT") for q in ctx), 1)
        app_table = services.Application._meta.db_table
        evidence_table = services.LinkedInEvidence._meta.db_table
        app_selects = [
            q
            for q in ctx.captured_queries
            if q["sql"].startswith("SELECT") and f'FROM "{app_table}"' in q["sql"]
        ]
        evidence_selects = [
            q
            for q in ctx.captured_queries
            if q["sql"].startswith("SELECT") and f'FROM "{evidence_table}"' in q["sql"]
        ]
        self.assertEqual(len(app_selects), 0)
        self.assertEqual(len(evidence_selects), 1)
        self.assertIn(f'JOIN "{app_table}"', evidence_selects[0]["sql"])
        self.assertLessEqual(len(ctx), 14)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["linkedin_status"], "verified")
        replay = post(verify, "li-api-1")
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(Decision.objects.filter(action="linkedin_verify").count(), 1)
        conflict = post({**verify, "issue": None}, "li-api-1")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "idempotency_conflict")
        stale = post(
            {"outcome": "mismatch", "issue": "private", "expected_status": "submitted"},
            "li-api-2",
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "state_conflict")
        self.assertTrue(
            AuditEvent.objects.filter(
                action="slack.applications.linkedin_review", api_principal=principal
            ).exists()
        )
        evidence = str(list(AuditEvent.objects.values("metadata", "changes")))
        evidence += str(list(IdempotencyRecord.objects.values("request_hash", "result")))
        evidence += first.content.decode()
        self.assertNotIn("linkedin.com", evidence)
        self.assertNotIn(application.linkedin_evidence.code, evidence)

    def test_api_refuses_both_rereview_outcomes_after_verification(self):
        application = self.submitted()
        services.review_linkedin(self.staff, application.pk, outcome="verify", confirmed=True)
        _, token = self.api_token()
        for outcome, fields in (
            ("verify", {"checklist": dict.fromkeys(services.LINKEDIN_CHECKLIST, True)}),
            ("mismatch", {"issue": "private"}),
        ):
            with self.subTest(outcome=outcome):
                refused = self.client.post(
                    f"/api/v1/admin/slack/applications/{application.public_id}/linkedin-review",
                    {"outcome": outcome, "expected_status": "mismatched", **fields},
                    content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY=f"li-api-refused-{outcome}",
                    HTTP_AUTHORIZATION=f"Bearer {token}",
                )
                self.assertEqual(refused.status_code, 409)
                self.assertEqual(refused.json()["error"]["code"], "state_conflict")
        self.assertEqual(LinkedInEvidence.objects.get().status, "verified")
        self.assertEqual(Decision.objects.filter(action="linkedin_verify").count(), 1)
        self.assertFalse(Decision.objects.filter(action="linkedin_mismatch").exists())

    def test_api_records_the_unverified_reason_as_the_cli_sends_it(self):
        # ``dtc slack applications linkedin-correct <uuid> unverified``.
        application = self.submitted()
        principal, token = self.api_token()
        path = f"/api/v1/admin/slack/applications/{application.public_id}/linkedin-review"

        def post(issue, key):
            return self.client.post(
                path,
                data=json.dumps(
                    {"outcome": "mismatch", "issue": issue, "expected_status": "submitted"}
                ),
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY=key,
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )

        refused = post("no-identity-proof", "li-unverified-api-0")
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(LinkedInEvidence.objects.get().issue, "")
        done = post("unverified", "li-unverified-api-1")
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.json()["issue"], "unverified")
        self.assertEqual(done.json()["linkedin_status"], "mismatched")
        self.assertEqual(done.json()["application"]["state"], "pending")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.linkedin_evidence.issue, "unverified")
        self.assertTrue(
            Decision.objects.filter(application=application, action="linkedin_mismatch").exists()
        )
        self.assertTrue(
            AuditEvent.objects.filter(
                action="slack.applications.linkedin_review", api_principal=principal
            ).exists()
        )
        replay = post("unverified", "li-unverified-api-1")
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(Decision.objects.filter(action="linkedin_mismatch").count(), 1)
        # The same readback the CLI prints after the correction.
        listed = self.client.get(
            "/api/v1/admin/slack/applications",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        ).json()["applications"][0]
        self.assertEqual(listed["state"], "pending")
        self.assertEqual(listed["linkedin"]["issue"], "unverified")
        self.assertEqual(EmailDelivery.objects.get().template_key, "slack-application-decision")


class ModerationCopyTests(Base):
    def setUp(self):
        super().setUp()
        self.grant(self.staff, "ban_members")
        self.studio = authenticated_studio_client(self.staff)
        voucher = Membership.objects.create(slack_user_id="UMODVCH01")
        spammer = Membership.objects.create(slack_user_id="UMODSPM01")
        child = Membership.objects.create(slack_user_id="UMODCHD01")
        InvitationEdge.objects.create(voucher=voucher, invitee=spammer, source="vouch")
        InvitationEdge.objects.create(voucher=spammer, invitee=child, source="vouch")

    def test_rows_are_labelled_and_the_outcome_form_follows_suspension(self):
        page = self.studio.get(reverse("studio:slack-moderation"), {"slack_user_id": "UMODSPM01"})
        body = page.content.decode()
        self.assertIn('UMODSPM01 <span class="status-pill">Incident</span>', body)
        self.assertIn('UMODVCH01 <span class="status-pill">Direct voucher</span>', body)
        self.assertIn("Root (not walked up)", body)
        self.assertNotIn("Record a confirmed Slack outcome", body)
        preview = page.context["preview"]
        done = self.studio.post(
            reverse("studio:slack-moderation-action"),
            {
                "slack_user_id": "UMODSPM01",
                "confirmed": "true",
                "expected_count": preview["affected_count"],
                "scope_token": preview["scope_token"],
                "idempotency_key": "mod-suspend",
            },
        )
        self.assertContains(done, "Record a confirmed Slack outcome")
        self.assertContains(
            done, "Deactivate the Slack accounts in Moderator, then record each outcome here."
        )
        again = self.studio.get(reverse("studio:slack-moderation"), {"slack_user_id": "UMODSPM01"})
        self.assertContains(again, "Record a confirmed Slack outcome")
        self.assertNotContains(again, "Suspend website access")
