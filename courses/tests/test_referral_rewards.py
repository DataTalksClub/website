"""Cohort invite page, referral leaderboard and milestone rewards (intake 8c371ed0).

Synthetic fixtures only: a DE-2027-shaped cohort with a 3-invite event reward
and a 10-invite download plus a second 10-invite event. The checks cover one
shared count (personal progress = leaderboard row = event gate), the
thresholds 2/3/9/10, unconfirmed, self, cross-campaign and repointed-cohort
invitees, privacy on the leaderboard, the protected download, the staff
preview, the post-confirmation handoff and the staff command.
"""

from __future__ import annotations

import io
import re
import uuid
from datetime import timedelta
from unittest.mock import patch

from community_base.events.models import Event
from django.core import signing
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, CourseRegistration, Enrollment, RegistrationCampaign
from courses.models.referral_rewards import ReferralReward, ReferralRewardSet
from courses.registration_confirmation import MANAGEMENT_TOKEN_SALT
from courses.services.invite_links import invite_code_for
from courses.services.referral_progress import (
    HIDDEN_NAME,
    ReferralScope,
    referral_leaderboard,
    referral_scope,
    reward_states,
    verified_invites,
)
from event_registrants.models import EventOperatorConfig, RegistrationRule
from events.registration_rules import may_register

PDF = b"%PDF-1.4 synthetic workbook fixture"


def _registration(campaign, email, *, user=None, confirmed=True, course=None, **extra):
    return CourseRegistration.objects.create(
        campaign=campaign,
        course=course or campaign.current_course,
        user=user,
        email=email,
        name="Real Name Should Not Leak",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        email_confirmed=confirmed,
        **extra,
    )


@override_settings(CANONICAL_ORIGIN="https://datatalks.club")
class ReferralBase(TestCase):
    def _scope(self) -> ReferralScope:
        scope = referral_scope(self.cohort)
        assert scope is not None
        return scope

    def setUp(self) -> None:
        super().setUp()
        self.cohort = Cohort.objects.create(
            slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp 2027"
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp", current_course=self.cohort
        )
        other_cohort = Cohort.objects.create(slug="ml-zoomcamp-2027", title="ML Zoomcamp 2027")
        self.other_campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp-2027", title="ML Zoomcamp", current_course=other_cohort
        )
        self.learner = User.objects.create_user(
            username="learner", email="learner@example.com", password="x"
        )
        self.inviter = _registration(self.campaign, "learner@example.com", user=self.learner)
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=9741,
            slug="cdc-postgres-debezium",
            title="Build a Live Analytics Pipeline from Postgres",
            status="upcoming",
            start_datetime=timezone.now() + timedelta(days=30),
        )
        EventOperatorConfig.objects.create(
            event=self.event,
            registration_rule=RegistrationRule.COURSE_REFERRALS,
            referral_campaign=self.campaign,
            referral_cohort=self.cohort,
            referral_threshold=3,
        )
        self.reward_set = ReferralRewardSet.objects.create(
            cohort=self.cohort, campaign=self.campaign, published=True
        )
        self.workshop = ReferralReward.objects.create(
            reward_set=self.reward_set,
            threshold=3,
            kind=ReferralReward.Kind.EVENT,
            title="Build a Live Analytics Pipeline from Postgres (CDC with Debezium)",
            description="A live hands-on workshop.",
            event=self.event,
            released=True,
        )
        self.workbook = ReferralReward.objects.create(
            reward_set=self.reward_set,
            threshold=10,
            kind=ReferralReward.Kind.DOWNLOAD,
            title="The Data Engineering Interview Workbook",
        )
        self.mock = ReferralReward.objects.create(
            reward_set=self.reward_set,
            threshold=10,
            position=1,
            kind=ReferralReward.Kind.EVENT,
            title="Live mock interview",
        )
        self.page = reverse(
            "cohort_referrals", args=[self.cohort.course.slug, self.cohort.identifier]
        )
        self.board_page = reverse(
            "cohort_referral_leaderboard", args=[self.cohort.course.slug, self.cohort.identifier]
        )

    def invite(self, count: int, **extra) -> list[CourseRegistration]:
        start = CourseRegistration.objects.filter(referred_by=self.inviter).count()
        return [
            _registration(
                self.campaign,
                f"friend{start + index}@example.com",
                referred_by=self.inviter,
                **extra,
            )
            for index in range(count)
        ]

    def signed_in(self, user=None) -> Client:
        client = Client()
        client.force_login(user or self.learner)
        return client

    def release_workbook(self) -> None:
        self.workbook.set_file(name="workbook.pdf", content_type="application/pdf", data=PDF)
        self.workbook.released = True
        self.workbook.save()

    def download_url(self, reward=None, cohort=None) -> str:
        cohort = cohort or self.cohort
        return reverse(
            "cohort_referral_reward_download",
            kwargs={
                "course_slug": cohort.course.slug,
                "cohort_identifier": cohort.identifier,
                "reward_id": (reward or self.workbook).pk,
            },
        )


class SharedCountTests(ReferralBase):
    def standing(self) -> tuple[int, dict, bool, int | None]:
        scope = referral_scope(self.cohort)
        assert scope is not None
        verified, inviter = verified_invites(self.learner, self.campaign, self.cohort.pk)
        board = referral_leaderboard(scope, viewer_inviter_id=inviter.pk)
        row = next((r for r in board.rows if r.is_you), board.you)
        unlocked = {state.reward.pk: state.unlocked for state in reward_states(scope, verified)}
        return (
            verified,
            unlocked,
            may_register(self.learner, self.event),
            (row.verified if row else None),
        )

    def test_thresholds_2_3_9_10_agree_everywhere(self) -> None:
        expected = {
            2: (False, False, False),
            3: (True, False, False),
            9: (True, False, False),
            10: (True, True, True),
        }
        reached = 0
        for target, (workshop, workbook, mock) in expected.items():
            self.invite(target - reached)
            reached = target
            verified, unlocked, gate, row = self.standing()
            with self.subTest(target=target):
                self.assertEqual(verified, target)
                self.assertEqual(row, target)
                self.assertEqual(unlocked[self.workshop.pk], workshop)
                self.assertEqual(gate, workshop)
                self.assertEqual(unlocked[self.workbook.pk], workbook)
                self.assertEqual(unlocked[self.mock.pk], mock)

    def test_unconfirmed_self_cross_campaign_and_rejected_do_not_count(self) -> None:
        self.invite(2)
        self.invite(3, confirmed=False)
        self.invite(1, status=CourseRegistration.Status.REJECTED)
        self.invite(1, source="xsell:ml")
        # Self: the inviter's own account on a second row.
        _registration(
            self.campaign, "learner-alt@example.com", user=self.learner, referred_by=self.inviter
        )
        # Cross-campaign: a registration elsewhere pointing at this inviter.
        _registration(self.other_campaign, "elsewhere@example.com", referred_by=self.inviter)
        verified, _unlocked, gate, row = self.standing()
        self.assertEqual(verified, 2)
        self.assertEqual(row, 2)
        self.assertFalse(gate)

    def test_repointed_campaign_keeps_the_cohort_count(self) -> None:
        self.invite(3)
        next_cohort = Cohort.objects.create(slug="de-zoomcamp-2028", title="DE Zoomcamp 2028")
        self.campaign.current_course = next_cohort
        self.campaign.save()
        # A later registration lands on the next edition and does not count here.
        self.invite(2, course=next_cohort)
        verified, unlocked, gate, row = self.standing()
        self.assertEqual((verified, row), (3, 3))
        self.assertTrue(unlocked[self.workshop.pk])
        self.assertTrue(gate)
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn('data-referral-link-state="closed"', body)
        self.assertNotIn("data-invite-copy", body)
        self.assertIn('data-referral-verified="3"', body)


class LeaderboardTests(ReferralBase):
    def test_ranks_ties_share_a_rank_in_stable_order_and_names_are_display_names(self) -> None:
        self.invite(3)
        second_user = User.objects.create_user(
            username="second", email="second@example.com", password="x"
        )
        second = _registration(self.campaign, "second@example.com", user=second_user)
        hidden_user = User.objects.create_user(
            username="hidden", email="hidden@example.com", password="x"
        )
        hidden = _registration(self.campaign, "hidden@example.com", user=hidden_user)
        for index in range(3):
            _registration(self.campaign, f"s{index}@example.com", referred_by=second)
        _registration(self.campaign, "h0@example.com", referred_by=hidden)
        Enrollment.objects.create(
            student=second_user, course=self.cohort, display_name="Brave Lovelace"
        )
        Enrollment.objects.create(
            student=hidden_user,
            course=self.cohort,
            display_name="Shy Turing",
            display_on_leaderboard=False,
        )
        board = referral_leaderboard(self._scope())
        rows = board.rows
        self.assertIsNone(board.you)
        self.assertEqual([(r.rank, r.verified) for r in rows], [(1, 3), (1, 3), (3, 1)])
        self.assertEqual(rows[1].name, "Brave Lovelace")
        self.assertEqual(rows[2].name, HIDDEN_NAME)
        # The first inviter has no enrollment: a stable generated name.
        again = referral_leaderboard(self._scope()).rows
        self.assertEqual(rows[0].name, again[0].name)
        self.assertNotIn("Real Name", rows[0].name)

        body = Client().get(self.board_page).content.decode()
        self.assertIn("Brave Lovelace", body)
        self.assertNotIn("Shy Turing", body)
        self.assertNotIn("@example.com", body)
        self.assertNotIn("Real Name Should Not Leak", body)
        self.assertNotIn(invite_code_for(self.learner), body)

    def test_viewer_outside_the_top_gets_their_own_row(self) -> None:
        self.invite(1)
        for index in range(3):
            user = User.objects.create_user(
                username=f"top{index}", email=f"top{index}@example.com", password="x"
            )
            reg = _registration(self.campaign, f"top{index}@example.com", user=user)
            _registration(self.campaign, f"t{index}a@example.com", referred_by=reg)
            _registration(self.campaign, f"t{index}b@example.com", referred_by=reg)
        board = referral_leaderboard(self._scope(), viewer_inviter_id=self.inviter.pk, limit=2)
        self.assertEqual(len(board.rows), 2)
        you = board.you
        assert you is not None
        self.assertEqual((you.rank, you.verified, you.is_you), (4, 1, True))
        self.assertEqual((board.total, board.viewer_rank), (4, 4))


STAFF_STRINGS = ("Staff:", "No event is linked yet.", "Not released yet.", "No file is uploaded")


class PageTests(ReferralBase):
    def assert_no_staff(self, body: str) -> None:
        for text in STAFF_STRINGS:
            self.assertNotIn(text, body)
        self.assertNotIn("data-referral-staff", body)
        self.assertNotIn("/admin/", body)

    def test_signed_out_sees_sign_in_thresholds_and_no_personal_status(self) -> None:
        self.invite(1)
        response = Client().get(self.page)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-cache", response["Cache-Control"])
        body = response.content.decode()
        self.assertIn('data-referral-link-state="signed_out"', body)
        self.assertEqual(body.count("cta-primary"), 1)
        self.assertIn(">Sign in<", body)
        # The ranking is its own page now; this one only links to it.
        self.assertNotIn("data-referral-row", body)
        self.assertIn(f'href="{self.board_page}"', body)
        self.assertIn("1 inviter so far", body)
        # Thresholds without personal status, and no track.
        self.assertIn('data-reward-group="3"', body)
        self.assertNotIn("more invite", body)
        self.assertNotIn("data-referral-track", body)
        self.assertNotIn("Unlocked", body)
        self.assert_no_staff(body)

    def test_eligible_learner_copies_their_link_as_the_one_primary_action(self) -> None:
        self.invite(3)
        self.invite(2, confirmed=False)
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn('data-referral-link-state="can_invite"', body)
        self.assertIn(f"?ref={invite_code_for(self.learner)}", body)
        self.assertEqual(body.count("cta-primary"), 1)
        # The canonical button include renders `type` before the extra
        # `data-*` attributes; the seam is the two attributes on one button.
        self.assertRegex(
            body,
            r"<button(?=[^>]*cta-primary)(?=[^>]*data-invite-copy)[^>]*>",
        )
        self.assertIn("readonly", body)
        self.assertIn("Share on LinkedIn", body)
        self.assertIn("data-invite-native-share", body)
        self.assertIn('data-referral-verified="3"', body)
        self.assertIn('data-referral-pending="2"', body)
        self.assertIn("3 verified · 2 waiting to confirm · 7 more for 2 rewards", body)
        # Pending invitees are a count, never names or addresses.
        self.assertNotIn("friend3@example.com", body)
        self.assertNotIn("Real Name Should Not Leak", body)
        self.assertIn(f'href="/events/{self.event.public_id}/{self.event.slug}"', body)
        self.assertIn("You are #1 of 1 inviter", body)
        self.assert_no_staff(body)

    def test_rewards_are_grouped_by_threshold(self) -> None:
        body = self.signed_in().get(self.page).content.decode()
        self.assertEqual(body.count('data-reward-group="10"'), 1)
        self.assertIn("10 invites · 2 rewards", body)
        self.assertEqual(body.count("10 invites"), 1)
        self.assertRegex(body, r">\s*3 invites\s*</h3>")
        # One milestone per distinct threshold, the shared one labelled.
        self.assertEqual(body.count("data-milestone="), 2)
        self.assertIn("10 · 2 rewards", body)
        self.assertIn('style="--at: 30%"', body)

    def test_each_reward_state(self) -> None:
        self.invite(2)
        body = self.signed_in().get(self.page).content.decode()
        # Locked: how many more, muted.
        self.assertIn("1 more invite<", body)
        self.assertIn("8 more invites<", body)
        self.assertIn("2 verified · 1 more for the workshop", body)
        self.invite(8)
        body = self.signed_in().get(self.page).content.decode()
        # Unlocked and ready: the action.
        self.assertIn(">Register for the workshop<", body)
        # Unlocked, not ready: the honest pill and the promise.
        self.assertIn("Unlocked · being prepared", body)
        self.assertIn("We'll email you", body)
        self.assertIn("every reward unlocked", body)
        self.release_workbook()
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn(f'href="{self.download_url()}"', body)
        self.assertIn(">Download<", body)
        self.assert_no_staff(body)

    def test_every_link_state(self) -> None:
        stranger = User.objects.create_user(username="s", email="s@example.com", password="x")
        body = self.signed_in(stranger).get(self.page).content.decode()
        self.assertIn('data-referral-link-state="not_registered"', body)
        self.assertIn(">Register for the course<", body)
        self.assertNotIn("data-referral-track", body)
        self.assertNotIn("more invite", body)
        unconfirmed = _registration(self.campaign, "s@example.com", user=stranger, confirmed=False)
        body = self.signed_in(stranger).get(self.page).content.decode()
        self.assertIn('data-referral-link-state="unconfirmed"', body)
        self.assertIn("Resend confirmation email", body)
        self.assertIn(reverse("registration_confirmation_resend"), body)
        # The token is timestamped (signing.dumps), so a render one second after
        # the test computed its own differs; check what the page's token means.
        token = re.search(r'name="token" value="([^"]+)"', body)
        assert token is not None, "the resend form carries no token"
        self.assertEqual(
            signing.loads(token.group(1), salt=MANAGEMENT_TOKEN_SALT),
            [unconfirmed.pk, unconfirmed.email_normalized],
        )
        self.assertNotIn("data-invite-copy", body)
        self.assertNotIn("data-referral-track", body)
        self.assertEqual(body.count("cta-primary"), 1)

    def test_closed_keeps_the_count(self) -> None:
        self.invite(4)
        self.campaign.is_active = False
        self.campaign.save()
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn('data-referral-link-state="closed"', body)
        self.assertIn("Invites are closed. Your 4 verified invites still count.", body)
        self.assertIn("data-referral-track", body)
        self.assertNotIn("data-invite-copy", body)

    def test_staff_get_one_folded_setup_panel(self) -> None:
        staff = User.objects.create_user(
            username="staff", email="staff@example.com", password="x", is_staff=True
        )
        body = self.signed_in(staff).get(self.page).content.decode()
        self.assertEqual(body.count("data-referral-staff"), 1)
        self.assertIn("Staff: reward setup (2 issues)", body)
        self.assertIn(
            reverse("admin:courses_referralrewardset_change", args=[self.reward_set.pk]), body
        )
        # Not on the learner rows.
        rewards = body[body.index("data-referral-rewards") : body.index("data-referral-staff")]
        self.assertNotIn("Staff:", rewards)

    def test_unpublished_rewards_are_a_staff_preview_only(self) -> None:
        self.reward_set.published = False
        self.reward_set.save()
        body = self.signed_in().get(self.page).content.decode()
        self.assertNotIn("data-referral-rewards", body)
        self.assert_no_staff(body)
        staff = User.objects.create_user(
            username="staff", email="staff@example.com", password="x", is_staff=True
        )
        body = self.signed_in(staff).get(self.page).content.decode()
        self.assertIn("Preview: learners cannot see these rewards yet", body)
        self.assertIn("No file is uploaded yet. Not released yet.", body)

    def test_a_cohort_without_rewards_still_has_link_and_progress(self) -> None:
        self.reward_set.delete()
        self.invite(2)
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn('data-referral-link-state="can_invite"', body)
        self.assertNotIn("data-referral-rewards", body)
        self.assertNotIn("data-referral-track", body)
        self.assertIn('data-referral-verified="2"', body)


class LeaderboardPageTests(ReferralBase):
    def inviter_with(self, name: str, count: int, *, confirmed_at=None) -> CourseRegistration:
        user = User.objects.create_user(username=name, email=f"{name}@example.com", password="x")
        reg = _registration(self.campaign, f"{name}@example.com", user=user)
        for index in range(count):
            _registration(
                self.campaign,
                f"{name}-{index}@example.com",
                referred_by=reg,
                email_confirmation_confirmed_at=confirmed_at,
            )
        Enrollment.objects.create(student=user, course=self.cohort, display_name=name.title())
        return reg

    def test_public_noindex_heading_and_links(self) -> None:
        self.invite(1)
        response = Client().get(self.board_page)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('<meta name="robots" content="noindex">', body)
        self.assertIn(">Invite leaderboard<", body)
        self.assertIn("Verified invites to Data Engineering Zoomcamp 2027 · 1 inviter", body)
        self.assertIn("← Invite friends", body)
        self.assertIn(">Course leaderboard<", body)
        self.assertNotIn("Staff:", body)

    def test_ties_use_competition_ranking_and_who_got_there_first(self) -> None:
        now = timezone.now()
        self.inviter_with("late", 2, confirmed_at=now)
        self.inviter_with("early", 2, confirmed_at=now - timedelta(days=2))
        self.inviter_with("middle", 2, confirmed_at=now - timedelta(days=1))
        self.inviter_with("last", 1, confirmed_at=now)
        board = referral_leaderboard(self._scope())
        self.assertEqual([r.name for r in board.rows], ["Early", "Middle", "Late", "Last"])
        self.assertEqual([r.rank for r in board.rows], [1, 1, 1, 4])
        self.assertEqual([r.tied_above for r in board.rows], [False, True, True, False])
        self.assertTrue(board.has_ties)
        body = Client().get(self.board_page).content.decode()
        self.assertEqual(body.count('<span aria-hidden="true">=</span>'), 2)
        self.assertIn("data-referral-tie-note", body)

    def test_you_row_outside_the_top_after_a_gap(self) -> None:
        self.invite(1)
        for index in range(3):
            self.inviter_with(f"top{index}", 2)
        with patch("courses.services.referral_progress.LEADERBOARD_SIZE", 2):
            body = self.signed_in().get(self.board_page).content.decode()
        self.assertEqual(body.count("data-referral-row"), 3)
        self.assertIn("referral-gap", body)
        self.assertEqual(body.count("data-referral-you"), 1)
        self.assertIn(">You<", body)

    def test_zero_invites_and_empty_board(self) -> None:
        body = self.signed_in().get(self.board_page).content.decode()
        self.assertIn("data-referral-empty", body)
        self.assertIn("No verified invites yet. Be the first.", body)
        self.assertEqual(body.count("cta-primary"), 1)
        self.inviter_with("other", 1)
        body = self.signed_in().get(self.board_page).content.decode()
        self.assertIn("You're not on the board yet. 1 verified invite puts you on it.", body)
        self.assertIn("Get your link", body)


class DownloadTests(ReferralBase):
    def test_signed_out_is_sent_to_log_in(self) -> None:
        self.release_workbook()
        response = Client().get(self.download_url())
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_nine_is_forbidden_ten_downloads_privately(self) -> None:
        self.release_workbook()
        self.invite(9)
        self.assertEqual(self.signed_in().get(self.download_url()).status_code, 403)
        self.invite(1)
        response = self.signed_in().get(self.download_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, PDF)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn(f'href="{self.download_url()}"', body)

    def test_unfinished_or_unpublished_rewards_are_not_found(self) -> None:
        self.invite(10)
        client = self.signed_in()
        # No file, not released.
        self.assertEqual(client.get(self.download_url()).status_code, 404)
        self.workbook.set_file(name="w.pdf", content_type="application/pdf", data=PDF)
        self.workbook.save()
        self.assertEqual(client.get(self.download_url()).status_code, 404)  # not released
        self.workbook.released = True
        self.workbook.save()
        self.assertEqual(client.get(self.download_url()).status_code, 200)
        self.reward_set.published = False
        self.reward_set.save()
        self.assertEqual(client.get(self.download_url()).status_code, 404)

    def test_another_cohort_url_or_an_event_reward_is_not_found(self) -> None:
        self.release_workbook()
        self.invite(10)
        other = self.other_campaign.current_course
        client = self.signed_in()
        self.assertEqual(client.get(self.download_url(cohort=other)).status_code, 404)
        self.assertEqual(client.get(self.download_url(reward=self.workshop)).status_code, 404)

    def test_invites_to_another_campaign_do_not_unlock(self) -> None:
        self.release_workbook()
        other_user = User.objects.create_user(username="o", email="o@example.com", password="x")
        other_inviter = _registration(self.other_campaign, "o@example.com", user=other_user)
        for index in range(10):
            _registration(self.other_campaign, f"x{index}@example.com", referred_by=other_inviter)
        self.assertEqual(self.signed_in(other_user).get(self.download_url()).status_code, 403)


class HandoffTests(ReferralBase):
    def test_confirmation_page_hands_the_signed_in_owner_their_link(self) -> None:
        from courses.registration_confirmation import issue_confirmation_token

        registration = _registration(self.campaign, "new@example.com", confirmed=False)
        user = User.objects.create_user(username="new", email="new@example.com", password="x")
        token = issue_confirmation_token(registration).email_confirmation_token
        url = reverse("registration_confirm", args=[token])
        body = self.signed_in(user).get(url).content.decode()
        self.assertIn("data-confirm-invite", body)
        self.assertIn(f'href="{self.page}"', body)
        # Signed out (or someone else): nothing personal.
        body = Client().get(url).content.decode()
        self.assertNotIn("data-confirm-invite", body)
        body = self.signed_in().get(url).content.decode()
        self.assertNotIn("data-confirm-invite", body)

    def test_cohort_page_links_the_invite_page_for_a_learner(self) -> None:
        cohort_url = reverse("cohort", args=[self.cohort.course.slug, self.cohort.identifier])
        body = self.signed_in().get(cohort_url).content.decode()
        self.assertIn("data-cohort-referrals-link", body)
        self.assertIn(self.page, body)
        self.assertNotIn("data-cohort-referrals-link", Client().get(cohort_url).content.decode())


class StaffCommandTests(ReferralBase):
    def run_command(self, *args: str) -> str:
        out = io.StringIO()
        call_command("referral_rewards", *args, stdout=out)
        return out.getvalue()

    def test_configure_add_link_upload_release(self) -> None:
        self.reward_set.delete()
        EventOperatorConfig.objects.filter(event=self.event).update(
            registration_rule=RegistrationRule.OPEN,
            referral_campaign=None,
            referral_cohort=None,
            referral_threshold=None,
        )
        spec = f"{self.cohort.course.slug}/{self.cohort.identifier}"
        self.run_command("configure", spec, "--campaign", self.campaign.slug)
        self.run_command(
            "add", spec, "--threshold", "3", "--kind", "event", "--title", "CDC workshop"
        )
        self.run_command(
            "add", spec, "--threshold", "10", "--kind", "download", "--title", "Workbook"
        )
        event_reward = ReferralReward.objects.get(title="CDC workshop")
        download = ReferralReward.objects.get(title="Workbook")
        shown = self.run_command("show", spec)
        self.assertIn("No event is linked yet.", shown)
        self.assertIn("published: False", shown)

        self.run_command("link-event", str(event_reward.pk), str(self.event.public_id))
        config = EventOperatorConfig.objects.get(event=self.event)
        self.assertEqual(
            (config.registration_rule, config.referral_cohort_id, config.referral_threshold),
            (RegistrationRule.COURSE_REFERRALS, self.cohort.pk, 3),
        )
        self.run_command("release", str(event_reward.pk))
        self.assertIn(
            f"#{event_reward.pk} at 3: event 'CDC workshop' - ready", self.run_command("show", spec)
        )

        from django.conf import settings

        path = settings.BASE_DIR / ".tmp" / "referral-test-workbook.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PDF)
        try:
            self.run_command("upload", str(download.pk), str(path))
        finally:
            path.unlink()
        download.refresh_from_db()
        self.assertEqual(
            (download.file_size, download.file_content_type), (len(PDF), "application/pdf")
        )
        self.assertIn("not ready: Not released yet.", self.run_command("show", spec))
