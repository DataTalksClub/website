"""``join_with_code``: the approval through a join code, end to end at the service."""

import re
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.utils import timezone

from slack_access import join_codes, services
from slack_access.forms import RULES_DOCUMENT_PATHS
from slack_access.invitation_delivery import invite_digest
from slack_access.join_code_approval import DECLINED_MESSAGE, join_with_code
from slack_access.models import (
    Application,
    Decision,
    InvitationEdge,
    Membership,
    RulesAcknowledgement,
    SlackJoinCode,
    SlackJoinCodeUse,
)
from slack_access.tests.test_join_codes import CODE, WORKSPACE, JoinCodeBase, roster_member


def token_of(delivery):
    return delivery.context_data["invite_url"].rstrip("/").rsplit("/", 1)[1]


class ApprovalTests(JoinCodeBase):
    def setUp(self):
        super().setUp()
        self.applicant = self.person("code-applicant")

    def use(self, user=None, code=CODE, *, accept_rules=False):
        return join_with_code(user or self.applicant, code=code, accept_rules=accept_rules)

    def test_approves_without_sponsor_profile_or_review(self):
        application = self.use(code=" dtc live-26 ")
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, "join_code")
        self.assertIsNone(application.sponsor)
        self.assertIsNone(application.vouch_key)
        self.assertEqual(application.approved_by, self.owner)
        self.assertEqual(application.join_code, self.code_row)
        self.assertEqual(application.invite_status(), "active")
        self.assertEqual(InvitationEdge.objects.count(), 0)
        self.assertEqual(
            list(Decision.objects.filter(application=application).values_list("action", flat=True)),
            ["apply", "approve_join_code"],
        )
        self.assertEqual(SlackJoinCodeUse.objects.get(application=application).state, "reserved")

    def test_one_email_with_a_working_invite(self):
        application = self.use()
        delivery = self.deliveries().get()
        self.assertEqual(delivery.recipient_email, self.applicant.email)
        self.assertEqual(invite_digest(token_of(delivery)), application.redirect_digest)
        self.assertIn("/community/slack/redeem/", delivery.context_data["invite_url"])

    def test_the_last_submission_wins_the_lock(self):
        """A request the caller saw pending is re-read under the lock before deciding."""
        stale = services.apply(self.applicant)
        Application.objects.filter(pk=stale.pk).update(state=Application.State.JOINED)
        with self.assertRaises(services.AlreadyInSlack):
            self.use()
        stale.refresh_from_db()
        self.assertEqual(stale.state, Application.State.JOINED)
        self.assertEqual(self.deliveries().count(), 0)
        self.assertEqual(SlackJoinCodeUse.objects.count(), 0)

    @override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
    def test_a_current_member_with_an_open_request_is_never_approved(self):
        """The member check rides the authoritative read, however the request began."""
        application = services.apply(self.applicant)
        self.assertEqual(application.state, Application.State.PENDING)
        roster_member(self.applicant)
        with self.assertRaises(services.AlreadyInSlack):
            self.use()
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.approval_source, "")
        self.assertEqual(self.deliveries().count(), 0)
        self.assertEqual(SlackJoinCodeUse.objects.count(), 0)

    def test_the_rules_are_recorded_only_with_the_submission(self):
        self.assertFalse(RulesAcknowledgement.objects.filter(user=self.applicant).exists())
        with self.assertRaises(join_codes.JoinCodeUnavailable):
            self.use(code="NOPE00001", accept_rules=True)
        self.assertFalse(RulesAcknowledgement.objects.filter(user=self.applicant).exists())
        self.use(accept_rules=True)
        accepted = RulesAcknowledgement.objects.get(user=self.applicant)
        self.assertEqual(accepted.documents, list(RULES_DOCUMENT_PATHS))
        self.use()
        self.assertEqual(RulesAcknowledgement.objects.filter(user=self.applicant).count(), 1)

    def test_a_repeat_changes_nothing(self):
        first = self.use()
        before = first.redirect_digest
        self.use()
        self.use(code="dtclive26")
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(
            Decision.objects.filter(application=first, action="approve_join_code").count(), 1
        )
        self.assertEqual(Application.objects.get(pk=first.pk).redirect_digest, before)
        self.assertEqual(SlackJoinCodeUse.objects.count(), 1)
        row = SlackJoinCode.objects.with_counts().get(pk=self.code_row.pk)
        self.assertEqual((row.joined_count, row.reserved_count), (0, 1))

    def test_pending_request_is_approved_on_the_spot(self):
        pending = services.apply(self.applicant)
        self.assertIsNotNone(pending.vouch_key)
        self.assertEqual(self.use().pk, pending.pk)
        pending.refresh_from_db()
        self.assertEqual(pending.state, Application.State.APPROVED)
        self.assertIsNone(pending.vouch_key)
        self.assertFalse(pending.awaiting_manual_renewal)

    def test_bad_code_writes_nothing(self):
        for code in ("NOPE00001", "", "abc"):
            with self.subTest(code=code), self.assertRaises(join_codes.JoinCodeUnavailable):
                self.use(code=code)
        self.disable(self.code_row)
        with self.assertRaises(join_codes.JoinCodeUnavailable):
            self.use()
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)

    def test_unverified_email_writes_nothing(self):
        self.applicant = self.person("code-unverified", verified=False)
        with self.assertRaises(services.UnverifiedAccountEmail):
            self.use()
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)

    def test_banned_account_writes_nothing(self):
        Membership.objects.create(
            user=self.applicant, slack_user_id="UBANNED01", banned_at=timezone.now()
        )
        with self.assertRaises(PermissionDenied):
            self.use()
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)

    def test_declined_request_is_not_admitted(self):
        application = services.apply(self.applicant)
        Application.objects.filter(pk=application.pk).update(state=Application.State.REJECTED)
        with self.assertRaises(PermissionDenied) as seen:
            self.use()
        self.assertEqual(str(seen.exception), DECLINED_MESSAGE)
        self.assertEqual(self.deliveries().count(), 0)

    def test_joined_request_is_already_in_slack(self):
        application = services.apply(self.applicant)
        Application.objects.filter(pk=application.pk).update(state=Application.State.JOINED)
        with self.assertRaises(services.AlreadyInSlack):
            self.use()
        self.assertEqual(self.deliveries().count(), 0)

    @override_settings(SLACK_WORKSPACE_ID="TTESTWP")
    def test_current_member_is_already_in_slack(self):
        roster_member(self.applicant)
        with self.assertRaises(services.AlreadyInSlack):
            self.use()
        self.assertFalse(Application.objects.exists())

    def test_full_code_admits_nobody_more(self):
        self.code_row = self.code(max_joins=1, code="CODEONE01")
        self.use(code="CODEONE01")
        other = self.person("code-second")
        with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
            join_with_code(other, code="CODEONE01")
        self.assertEqual(seen.exception.reason, "full")
        self.assertFalse(Application.objects.filter(user=other).exists())
        self.assertEqual(self.deliveries().count(), 1)


class LapsedInviteTests(JoinCodeBase):
    def setUp(self):
        super().setUp()
        self.applicant = self.person("code-lapsed")
        self.application = join_with_code(self.applicant, code=CODE)
        Application.objects.filter(pk=self.application.pk).update(
            redirect_issued_at=timezone.now() - timedelta(hours=25)
        )

    def refresh(self):
        self.application.refresh_from_db()
        return self.application

    def test_the_request_page_cannot_refresh_it(self):
        with self.assertRaises(PermissionDenied) as seen:
            services.reissue(self.applicant)
        self.assertIn("join code", str(seen.exception))
        self.assertEqual(self.refresh().invite_status(), "expired")

    def test_the_same_code_again_mints_one_invite_and_no_email(self):
        before = self.application.redirect_digest
        self.assertEqual(self.use().invite_status(), "active")
        self.assertNotEqual(self.refresh().redirect_digest, before)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(
            Decision.objects.filter(
                application=self.application, action="join_code_reissue"
            ).count(),
            1,
        )

    def use(self, code=CODE):
        return join_with_code(self.applicant, code=code)

    def test_another_code_approves_anew_with_its_own_email(self):
        second = self.code(code="CODENEW01")
        self.use("CODENEW01")
        self.refresh()
        self.assertEqual(self.application.join_code, second)
        self.assertEqual(self.deliveries().count(), 2)
        self.assertEqual(
            Decision.objects.filter(
                application=self.application, action="approve_join_code"
            ).count(),
            2,
        )
        row = SlackJoinCode.objects.with_counts().get(pk=self.code_row.pk)
        self.assertEqual((row.joined_count, row.reserved_count), (0, 0))

    def test_a_lapsed_seat_goes_to_the_next_person(self):
        single = self.code(max_joins=1, code="CODEONE02")
        join_with_code(self.applicant, code="CODEONE02")
        Application.objects.filter(user=self.applicant).update(
            redirect_issued_at=timezone.now() - timedelta(hours=25)
        )
        other = self.person("code-next")
        self.assertEqual(join_with_code(other, code="CODEONE02").state, Application.State.APPROVED)
        row = SlackJoinCode.objects.with_counts().get(pk=single.pk)
        self.assertEqual((row.joined_count, row.reserved_count, row.remaining), (0, 1, 0))

    def test_revoked_or_expired_code_refuses_the_refresh(self):
        self.disable(self.code_row)
        with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
            self.use()
        self.assertEqual(seen.exception.reason, "revoked")
        self.assertEqual(self.refresh().invite_status(), "expired")
        self.assertEqual(self.deliveries().count(), 1)

    def test_a_consumed_invite_cannot_be_refreshed_from_anywhere(self):
        """A used invitation is final: no request-page reissue, no code-page renewal."""
        Application.objects.filter(pk=self.application.pk).update(
            redirect_digest="",
            redirect_consumed_at=timezone.now() - timedelta(hours=20),
            redirect_issued_at=timezone.now() - timedelta(hours=22),
        )
        self.assertEqual(self.refresh().invite_status(), "used")
        with self.assertRaises(PermissionDenied) as seen:
            services.reissue(self.applicant)
        self.assertIn("join code", str(seen.exception))
        self.assertEqual(self.use().invite_status(), "used")
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(self.refresh().invite_status(), "used")

    def test_email_key_is_one_per_request_and_code(self):
        keys = set(self.deliveries().values_list("idempotency_key", flat=True))
        self.assertEqual(len(keys), 1)
        self.assertTrue(re.fullmatch(r"[\w:-]+", keys.pop()))


class DigestTests(JoinCodeBase):
    """``join_with_code_digest``: the completion entry for a code typed earlier."""

    def complete(self, user=None, *, digest=None):
        from slack_access.join_code_approval import join_with_code_digest

        return join_with_code_digest(
            user or self.applicant_person(), digest=digest or self.code_row.digest
        )

    def applicant_person(self):
        if not hasattr(self, "_applicant"):
            self._applicant = self.person("digest-applicant")
        return self._applicant

    def test_completes_the_join_from_the_digest_alone(self):
        application = self.complete()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, "join_code")
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(SlackJoinCodeUse.objects.get(application=application).state, "reserved")

    def test_an_unknown_digest_refuses(self):
        from slack_access.join_codes import JoinCodeUnavailable

        with self.assertRaises(JoinCodeUnavailable):
            self.complete(digest="f" * 64)
        self.assertEqual(Application.objects.count(), 0)

    def test_revalidates_the_code_at_completion_time(self):
        from slack_access.join_codes import JoinCodeUnavailable

        digest = self.code_row.digest
        past = timezone.now() - timedelta(seconds=1)
        self.disable(self.code_row)
        with self.assertRaises(JoinCodeUnavailable):
            self.complete(digest=digest)
        self.code(code="DIGOLD01", expires_at=past, starts_at=past - timedelta(hours=1))
        with self.assertRaises(JoinCodeUnavailable):
            self.complete(digest=join_codes.join_code_digest("DIGOLD01"))
        self.code(max_joins=1, code="DIGFULL1")
        another = self.person("digest-seat-taker")
        join_with_code(another, code="DIGFULL1")
        with self.assertRaises(JoinCodeUnavailable):
            self.complete(digest=join_codes.join_code_digest("DIGFULL1"))
        self.assertEqual(Application.objects.filter(user=self.applicant_person()).count(), 0)

    def test_replay_after_completion_is_idempotent(self):
        first = self.complete()
        second = self.complete()
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(second.state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(
            SlackJoinCodeUse.objects.filter(application=first).count(),
            1,
        )
