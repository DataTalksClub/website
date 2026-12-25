import logging
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from core.safe_logging import SafeJsonFormatter
from slack_access import roster, services
from slack_access.forms import KNOWN_MEMBER_VOUCH_WARNING, VOUCH_WARNING
from slack_access.models import (
    Application,
    Decision,
    InvitationEdge,
    JoinFlowAppeal,
    JoinObservation,
    MemberJoinEvent,
    Membership,
    RosterMember,
    Suspension,
)
from slack_access.monitoring import poll_joins
from slack_access.slack_api import (
    ACTIVE,
    RosterAccount,
    RosterExport,
    SlackMember,
    SlackReadError,
)


@override_settings(SLACK_INVITE_URL="https://join.slack.com/t/synthetic/shared_invite/test")
class FlowTests(TestCase):
    def person(self, name, *, verified=True, staff=False):
        user = get_user_model().objects.create_user(
            username=name,
            email=f"dev+{name}@dtcdev.click",
            is_staff=staff,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def setUp(self):
        self.applicant = self.person("applicant")
        self.sponsor = self.person("sponsor")
        self.member = Membership.objects.create(user=self.sponsor, slack_user_id="U000001")
        self.staff = self.person("reviewer", staff=True)
        self.enterContext(override_settings(SLACK_STAFF_APPROVER_EMAIL=self.staff.email))
        self.staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="slack_access",
                codename__in=["review_applications", "ban_members"],
            )
        )
        # The request page's form is the profile-completion step (intake 2955fb98).
        self.profile = {
            "about_me": "Study data",
            "public_profile_consent": "on",
            "rules_guidelines": "on",
            "rules_asking": "on",
            "rules_promotion": "on",
        }

    def apply(self, user=None, sponsor=True):
        from slack_access import request_details

        applicant = user or self.applicant
        application = services.apply(applicant, sponsor=self.member if sponsor else None)
        request_details.save_profile(applicant, dict(self.profile))
        return application

    def approved(self):
        application = self.apply()
        return services.review(self.staff, application.pk, approve=True)

    def invite_token(self):
        # The raw token exists only in the approval email; the database keeps a digest.
        delivery = EmailDelivery.objects.get(
            recipient_email=self.applicant.email, template_key="slack-access"
        )
        return delivery.context_data["invite_url"].rstrip("/").rsplit("/", 1)[1]

    def test_application_requires_verified_identity_and_private_answers(self):
        with self.assertRaises(PermissionDenied):
            self.apply(self.person("unverified", verified=False))
        self.client.force_login(self.applicant)
        # The profile lives where every member edits it; the vouch method's
        # one form opens the request with the sharing consent (#670).
        from slack_access import request_details

        request_details.save_profile(self.applicant, dict(self.profile))
        response = self.client.post(reverse("slack-access:join-vouch"), self.profile)
        self.assertEqual(response.status_code, 302)
        application = Application.objects.get(user=self.applicant)
        vouch_url = reverse("slack-access:vouch", args=[application.vouch_key])
        response = self.client.get(vouch_url)
        self.assertNotContains(response, escape(VOUCH_WARNING))
        self.assertContains(response, "Your community profile as members see it")
        self.assertContains(response, self.profile["about_me"])
        self.assertNotContains(Client().get(vouch_url), self.profile["about_me"])
        self.client.force_login(self.sponsor)
        member_page = self.client.get(vouch_url)
        self.assertContains(member_page, escape(VOUCH_WARNING))
        self.assertNotContains(member_page, self.applicant.email)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        # The newsletter is managed separately: applying neither subscribes nor
        # unsubscribes.  A new account starts unsubscribed (accounts 0012).
        self.applicant.refresh_from_db()
        self.assertFalse(self.applicant.newsletter_subscribed)

    def test_unverified_voucher_can_request_account_email_verification_and_return(self):
        cache.clear()
        application = self.apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        EmailAddress.objects.filter(user=self.sponsor).update(verified=False)
        self.sponsor.newsletter_confirmation_sent_at = timezone.now()
        self.sponsor.save(update_fields=["newsletter_confirmation_sent_at"])
        self.client.force_login(self.sponsor)

        page = self.client.get(url)
        self.assertContains(page, "Your email is not verified. Confirm it before you can vouch.")
        self.assertNotContains(page, "Confirm my vouch")
        self.assertNotContains(page, "Confirm your email to keep receiving course updates")
        self.assertEqual(self.client.post(url, {"acknowledge": "on"}).status_code, 403)
        self.assertFalse(Decision.objects.filter(application=application, action="vouch").exists())

        verification = reverse(
            "account_email_verification_sent", query={"verify": "account", "next": url}
        )
        self.assertContains(page, escape(verification))
        self.assertContains(self.client.get(verification), "Send verification email")
        self.assertFalse(EmailDelivery.objects.filter(recipient_email=self.sponsor.email).exists())
        self.client.post(
            reverse("account_email_verification_sent"),
            {"verify": "account", "next": url, "email": self.applicant.email},
        )
        delivery = EmailDelivery.objects.get(recipient_email=self.sponsor.email)
        self.assertEqual(delivery.purpose, "account-verify-email")
        link = urlsplit(delivery.context_data["verify_url"])
        self.assertEqual(parse_qs(link.query), {"next": [url]})
        self.client.get(f"{link.path}?{link.query}")
        self.assertFalse(EmailAddress.objects.get(user=self.sponsor).verified)
        self.assertRedirects(self.client.post(link.path, {"next": url}), url)
        verified_page = self.client.get(url)
        self.assertContains(verified_page, "Confirm my vouch")
        self.assertNotContains(verified_page, "Email confirmation reminder")
        self.sponsor.refresh_from_db()
        self.assertFalse(self.sponsor.newsletter_subscribed)

    def test_only_active_slack_members_get_the_form_and_can_submit_a_vouch(self):
        application = self.apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        for state in ("nonmember", "absent", "suspended", "deactivated"):
            with self.subTest(state=state):
                account = self.person(state)
                if state != "nonmember":
                    member = Membership.objects.create(
                        user=account,
                        slack_user_id=f"U-{state}",
                        present=state != "absent",
                        suspension=Suspension.JOIN_FLOW if state == "suspended" else "",
                    )
                    if state == "deactivated":
                        RosterMember.objects.create(
                            workspace_id="TSYNTHETIC",
                            slack_user_id=member.slack_user_id,
                            membership=member,
                            slack_state=RosterMember.SlackState.DEACTIVATED,
                            state_source="roster",
                            state_recorded_at=timezone.now(),
                        )
                self.client.force_login(account)
                response = self.client.get(url)
                self.assertContains(response, "Only current DataTalks.Club Slack members can vouch")
                self.assertNotContains(response, "Confirm my vouch")
                self.assertEqual(self.client.post(url, {"acknowledge": "on"}).status_code, 403)
        self.assertFalse(Decision.objects.filter(application=application, action="vouch").exists())

    def test_fresh_vouch_uses_the_bare_page_and_the_old_form_action_still_works(self):
        application = self.apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.assertFalse(url.endswith("/"))
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.get(f"{url}/?x=%2F&x=")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], f"{url}?x=%2F&x=")

        self.client.force_login(self.sponsor)
        response = self.client.post(f"{url}/", {"acknowledge": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Decision.objects.filter(application=application, action="vouch").exists())

    def test_staff_permission_and_vouch_required(self):
        application = self.apply(sponsor=False)
        with self.assertRaises(PermissionDenied):
            services.review(self.applicant, application.pk, approve=True)
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=True)
        services.vouch(self.sponsor, application.vouch_key)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=True)
        self.assertTrue(Decision.objects.filter(application=application, action="vouch").exists())

    def test_vouch_requires_acknowledgement_and_blocks_self_and_reparenting(self):
        application = self.apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.force_login(self.sponsor)
        self.assertContains(self.client.get(url), escape(VOUCH_WARNING))
        self.client.post(url, {})
        application.refresh_from_db()
        self.assertIsNone(application.sponsor_id)
        self.assertContains(self.client.post(url, {"acknowledge": "on"}), "Your vouch is recorded")
        other = self.person("other")
        Membership.objects.create(user=other, slack_user_id="U000003")
        with self.assertRaises(PermissionDenied):
            services.vouch(other, application.vouch_key)
        Membership.objects.create(user=self.applicant, slack_user_id="U000002")
        with self.assertRaises(PermissionDenied):
            services.vouch(self.applicant, application.vouch_key)

    def test_vouch_csrf_and_anonymous_cannot_confirm(self):
        application = self.apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.sponsor)
        self.assertEqual(client.post(url, {"acknowledge": "on"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"acknowledge": "on"}).status_code, 403)

    def test_inactive_vouch_links_have_one_public_response(self):
        application = self.apply(sponsor=False)
        used_url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.force_login(self.sponsor)
        self.assertContains(
            self.client.post(used_url, {"acknowledge": "on"}), "Your vouch is recorded"
        )
        self.client.logout()

        for url in (used_url, reverse("slack-access:vouch", args=[uuid4()])):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(
                    response,
                    "This vouching link is no longer valid. "
                    "It's likely that the person who requested a vouch already received it.",
                )
                self.assertNotContains(response, "Request for site account")
                self.assertNotContains(response, "Confirm my vouch")
                self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")

    def test_join_invalidates_link_and_preserves_website_sponsor(self):
        application = self.approved()
        token = self.invite_token()
        observation = services.observe_join(
            "U000002", self.applicant.email, joined_at=timezone.now()
        )
        self.assertEqual(observation.classification, "website_approved")
        self.assertEqual(Membership.objects.get(user=self.applicant).sponsor, self.member)
        application.refresh_from_db()
        self.assertEqual(application.state, "joined")
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, token)

    def test_branch_ban_includes_voucher_siblings_descendants_and_pending(self):
        self.approved()
        token = self.invite_token()
        services.observe_join("U000002", self.applicant.email, joined_at=timezone.now())
        child = Membership.objects.get(user=self.applicant)
        # Joining as a vouched applicant recorded the voucher -> invitee edge.
        self.assertEqual(InvitationEdge.objects.get(invitee=child).voucher, self.member)
        sibling = self.person("sibling")
        sibling_member = Membership.objects.create(user=sibling, slack_user_id="U000003")
        InvitationEdge.objects.create(voucher=self.member, invitee=sibling_member, source="vouch")
        grandchild = Membership.objects.create(slack_user_id="U000004")
        InvitationEdge.objects.create(voucher=child, invitee=grandchild, source="vouch")
        pending = self.apply(self.person("pending"))
        self.assertEqual(services.ban(self.staff, child.pk), 4)
        for member in (self.member, child, sibling_member, grandchild):
            member.refresh_from_db()
            self.assertIsNotNone(member.banned_at)
        pending.refresh_from_db()
        self.assertEqual(pending.state, "banned")
        with self.assertRaises(PermissionDenied):
            services.active_member(self.sponsor)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, token)
        with self.assertRaises(PermissionDenied):
            self.apply(self.person("later"))
        self.assertEqual(services.ban(self.staff, child.pk), 4)

    def test_monitor_classification_and_no_moderation_side_effects(self):
        self.approved()
        before = self.member.banned_at
        roster.import_roster(
            RosterExport(
                "TSYNTH1", [RosterAccount(SlackMember("U000001", self.sponsor.email), ACTIVE)], {}
            )
        )
        self.assertEqual(JoinObservation.objects.get().classification, "historical")
        with patch("slack_access.roster.SlackReadClient") as cls:
            cls.return_value.members.return_value = [SlackMember("U000001", self.sponsor.email)]
            cls.return_value.members.return_value += [
                SlackMember("U000002", self.applicant.email),
                SlackMember("U000003", "dev+outside@dtcdev.click"),
            ]
            counts = poll_joins()
            self.assertEqual(counts["unknown"], 1)
            self.assertEqual(counts["outside_flow"], 1)
            self.assertEqual(sum(poll_joins().values()), 0)
        self.member.refresh_from_db()
        self.assertEqual(self.member.banned_at, before)
        self.assertEqual(JoinObservation.objects.count(), 3)

    def test_monitor_does_not_claim_approval_after_actual_join(self):
        application = self.approved()
        observation = services.observe_join(
            "U000002",
            self.applicant.email,
            joined_at=application.approved_at - timedelta(seconds=5),
        )
        self.assertEqual(observation.classification, "outside_flow")

    def test_monitor_failure_does_not_advance_baseline(self):
        roster.import_roster(RosterExport("TSYNTH1", [], {}))
        with patch("slack_access.roster.SlackReadClient") as cls:
            cls.return_value.members.side_effect = SlackReadError("ratelimited")
            with self.assertRaises(SlackReadError):
                poll_joins()
        self.assertFalse(JoinObservation.objects.exists())

    def test_member_invite_warning_and_banned_sponsor(self):
        self.client.force_login(self.sponsor)
        url = reverse("slack-access:invite")
        page = self.client.get(url)
        self.assertContains(page, escape(KNOWN_MEMBER_VOUCH_WARNING))
        self.assertContains(page, "I know this person and accept this responsibility.")
        self.assertNotContains(page, "look at their public profile")
        response = self.client.post(url, {"acknowledge": "on"})
        invite_url = response.context["invite_url"]
        # The invitation opens the vouch method's page (#670).
        self.assertTrue(
            invite_url.startswith("http://testserver/community/slack/join/vouch?invite=")
        )
        query = urlsplit(invite_url).query
        token = parse_qs(query)["invite"][0]
        self.client.force_login(self.applicant)
        # The invitation rides the page through the "one more step": the
        # applicant completes the profile, comes back, and the form carries
        # the signed token (the query string keeps it either way).
        from slack_access import request_details

        request_details.save_profile(self.applicant, dict(self.profile))
        self.assertContains(
            self.client.get(f"/community/slack/join/vouch?{query}"),
            f'name="invite" value="{token}"',
        )
        response = self.client.post(
            f"/community/slack/join/vouch?{query}", {**self.profile, "invite": token}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Application.objects.get(user=self.applicant).sponsor, self.member)
        services.ban(self.staff, self.member.pk)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_pending_vouch_page_carries_the_owners_warning_before_the_checkbox(self):
        self.assertEqual(
            VOUCH_WARNING,
            "If you know this person, vouch only if you trust them to join. "
            "If you haven't met them, look at their public profile and check that it belongs "
            "to a real person before you decide. If you're unsure, leave the request "
            "unconfirmed. By vouching, you take responsibility for this person with your own "
            "Slack account. If someone you vouch for is confirmed to be a spammer, both "
            "accounts can be suspended.",
        )
        application = self.apply(sponsor=False)
        self.client.force_login(self.sponsor)
        page = self.client.get(reverse("slack-access:vouch", args=[application.vouch_key]))
        body = page.content.decode()
        self.assertLess(body.index(escape(VOUCH_WARNING)), body.index('name="acknowledge"'))
        self.assertLess(body.index('name="acknowledge"'), body.index("Confirm my vouch"))
        self.assertIn('id="slack-responsibility-warning" role="note"', body)
        self.assertIn(
            escape(
                "I've checked who this person is and accept responsibility for vouching for them."
            ),
            body,
        )
        self.assertNotContains(page, "Confirm only after reading the responsibility warning.")
        self.assertNotContains(page, "Required fields.")
        self.assertContains(page, 'aria-describedby="slack-responsibility-warning"')
        # A stranger's request can be vouched for; nothing else moved.
        self.assertIn("Request for site account #", body)
        self.assertIn('name="csrfmiddlewaretoken"', body)
        self.assertNotIn(escape(KNOWN_MEMBER_VOUCH_WARNING), body)
        self.assertNotIn("I know this person and accept this responsibility.", body)

    def test_appeal_vouch_page_keeps_the_known_member_warning(self):
        # A join-flow appeal takes the same two routes as a new request, but its
        # vouch still comes from a member who knows the person: the wording
        # that allows vouching for a stranger is for pending requests only.
        application = self.apply(sponsor=False)
        join = MemberJoinEvent.objects.create(
            event_id="synthetic-appeal-join",
            workspace_id="T0000001",
            slack_user_id="U000009",
            event_time=timezone.now(),
            classification=MemberJoinEvent.Classification.REVIEW,
            reason="synthetic",
            intended_action=MemberJoinEvent.IntendedAction.REVIEW,
            enforcement=MemberJoinEvent.Enforcement.NOT_REQUESTED,
        )
        JoinFlowAppeal.objects.create(join=join, application=application)
        Application.objects.filter(pk=application.pk).update(
            state=Application.State.BANNED, suspension=Suspension.JOIN_FLOW
        )
        self.client.force_login(self.sponsor)
        page = self.client.get(reverse("slack-access:vouch", args=[application.vouch_key]))
        self.assertContains(page, "The community team reviews the appeal.")
        self.assertContains(page, escape(KNOWN_MEMBER_VOUCH_WARNING))
        self.assertContains(page, "I know this person and accept this responsibility.")
        self.assertIn('id="slack-responsibility-warning" role="note"', page.content.decode())
        self.assertNotContains(page, escape(VOUCH_WARNING))

    def test_pending_request_shares_the_vouch_link_from_the_vouch_method_page(self):
        application = self.apply(sponsor=False)
        self.client.force_login(self.applicant)
        # The request page names the methods; the link itself lives on the
        # vouch method's page (#670), behind its one consent form.
        request_page = self.client.get(reverse("slack-access:application"))
        self.assertContains(request_page, "Ask a member to vouch")
        self.assertNotContains(request_page, str(application.vouch_key))
        self.assertEqual(
            self.client.post(reverse("slack-access:join-vouch"), self.profile).status_code, 302
        )
        page = self.client.get(reverse("slack-access:join-vouch"))
        vouch_url = (
            f"http://testserver{reverse('slack-access:vouch', args=[application.vouch_key])}"
        )
        # The owner's post, with the request's own vouch link as its last line.
        self.assertContains(page, f">{vouch_url}</textarea>")
        for paragraph in (
            "Hey everyone! I'm [name], and I [say a little about what you do].",
            "I'd like to join the DataTalksClub Slack to [say what you want to learn or discuss].",
            "If you're already a member and feel comfortable vouching for me, could you use "
            "the link below?",
        ):
            self.assertContains(page, f"<p>{paragraph}</p>", html=False)
        self.assertContains(page, f"<p>{vouch_url}</p>")
        # No editor here: the bio stays on the community profile. The method
        # page draws the link only; the profile shows to members on the vouch
        # page, and never to a stranger.
        self.assertNotContains(page, self.profile["about_me"])
        # Never a single-use invitation or another applicant's link.
        self.assertNotContains(page, "?invite=")
        self.assertNotContains(page, 'value="redeem"')
        self.assertIn("no-store", page["Cache-Control"])

    def test_token_paths_are_redacted_from_django_error_logs(self):
        token = "synthetic-redaction-canary"
        record = logging.LogRecord(
            "django.request",
            logging.ERROR,
            __file__,
            1,
            "Internal Server Error: %s",
            (f"/community/slack/redeem/{token}",),
            None,
        )
        record.route = {"path": f"/community/slack/vouch/{token}"}
        output = SafeJsonFormatter().format(record)
        self.assertNotIn(token, output)
        self.assertIn("[token]", output)

    def test_reviewer_page_requires_staff_session_and_explicit_permission(self):
        self.apply()
        url = reverse("studio:slack-review")
        self.client.force_login(self.applicant)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.staff.user_permissions.add(
            Permission.objects.get(content_type__app_label="core", codename="access_studio")
        )
        self.client.force_login(self.staff)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        # The staff review shows the profile bio from the applicant's profile.
        self.assertContains(response, self.profile["about_me"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.client.post(url).status_code, 405)
        invalid = self.client.post(
            reverse("studio:slack-review-action"),
            {
                "application_id": "oops",
                "action": "approve",
                "expected_state": "pending",
                "idempotency_key": "synthetic-invalid-target",
            },
        )
        self.assertEqual(invalid.status_code, 400)

    def test_unknown_join_without_email_is_unresolved(self):
        observation = services.observe_join("U000004")
        self.assertEqual(observation.classification, "unknown")

    def test_join_conflicting_member_identity_does_not_revoke_other_application(self):
        self.approved()
        token = self.invite_token()
        Membership.objects.create(user=self.applicant, slack_user_id="U000005")
        observation = services.observe_join("U000006", self.applicant.email)
        self.assertEqual(observation.classification, "unknown")
        self.assertIsNone(observation.application_id)
        self.assertIsNone(Membership.objects.get(slack_user_id="U000006").user_id)
        # The other application's invite still answers: its confirmation is recorded.
        application = services.redeem(self.applicant, token)
        self.assertEqual(application.user, self.applicant)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertIsNotNone(application.redirect_consumed_at)

    def test_pending_vouch_never_pulls_an_existing_member_without_an_edge_into_a_ban(self):
        existing = self.person("existing-member")
        existing_member = Membership.objects.create(user=existing, slack_user_id="U000007")
        self.apply(existing)
        pending_user = self.person("existing-child")
        pending = services.apply(pending_user, sponsor=existing_member)
        unconfirmed = self.apply(self.person("unconfirmed"))
        self.assertEqual(services.ban(self.staff, self.member.pk), 1)
        existing_member.refresh_from_db()
        pending.refresh_from_db()
        unconfirmed.refresh_from_db()
        self.assertIsNone(existing_member.banned_at)
        self.assertEqual(pending.state, "pending")
        # The voucher's not-yet-confirmed applicant is downstream and is revoked.
        self.assertEqual(unconfirmed.state, "banned")
        self.assertEqual(services.active_member(existing), existing_member)

    @patch("slack_access.rate_limits.LIMIT", 2)
    def test_business_rate_limit_and_harmless_vouch_replay(self):
        application = self.apply(sponsor=False)
        self.client.force_login(self.sponsor)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.assertEqual(self.client.post(url, {"acknowledge": "on"}).status_code, 200)
        self.assertEqual(self.client.post(url, {"acknowledge": "on"}).status_code, 200)
        self.assertEqual(
            Decision.objects.filter(application=application, action="vouch").count(), 1
        )
        rejected = self.client.post(url, {"acknowledge": "on"})
        self.assertEqual(rejected.status_code, 429)
        self.assertGreater(int(rejected["Retry-After"]), 0)
        self.assertIn("no-store", rejected["Cache-Control"])

    def test_rate_window_recovers_without_retaining_action_history(self):
        from slack_access.models import ActionBucket
        from slack_access.rate_limits import AdmissionDenied, admit

        now = timezone.now()
        with patch("slack_access.rate_limits.LIMIT", 1):
            admit(self.applicant.pk, now=now)
            with self.assertRaises(AdmissionDenied):
                admit(self.applicant.pk, now=now)
            admit(self.applicant.pk, now=now + timedelta(seconds=61))
        self.assertEqual(ActionBucket.objects.get().hits, 1)
