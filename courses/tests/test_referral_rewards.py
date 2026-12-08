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
import uuid
from datetime import timedelta

from community_base.events.models import Event
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, CourseRegistration, Enrollment, RegistrationCampaign
from courses.models.referral_rewards import ReferralReward, ReferralRewardSet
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
        rows, you = referral_leaderboard(scope, viewer_inviter_id=inviter.pk)
        row = next((r for r in rows if r.is_you), you)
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
        rows, you = referral_leaderboard(self._scope())
        self.assertIsNone(you)
        self.assertEqual([(r.rank, r.verified) for r in rows], [(1, 3), (1, 3), (3, 1)])
        self.assertEqual(rows[1].name, "Brave Lovelace")
        self.assertEqual(rows[2].name, HIDDEN_NAME)
        # The first inviter has no enrollment: a stable generated name.
        again, _ = referral_leaderboard(self._scope())
        self.assertEqual(rows[0].name, again[0].name)
        self.assertNotIn("Real Name", rows[0].name)

        body = Client().get(self.page).content.decode()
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
        rows, you = referral_leaderboard(self._scope(), viewer_inviter_id=self.inviter.pk, limit=2)
        self.assertEqual(len(rows), 2)
        self.assertIsNotNone(you)
        assert you is not None
        self.assertEqual((you.rank, you.verified, you.is_you), (4, 1, True))


class PageTests(ReferralBase):
    def test_signed_out_sees_sign_in_and_the_leaderboard(self) -> None:
        self.invite(1)
        response = Client().get(self.page)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-cache", response["Cache-Control"])
        body = response.content.decode()
        self.assertIn('data-referral-link-state="signed_out"', body)
        self.assertEqual(body.count("cta-primary"), 1)
        self.assertIn("data-referral-row", body)

    def test_eligible_learner_copies_their_link_as_the_one_primary_action(self) -> None:
        self.invite(3)
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn('data-referral-link-state="can_invite"', body)
        self.assertIn(f"?ref={invite_code_for(self.learner)}", body)
        self.assertEqual(body.count("cta-primary"), 1)
        self.assertRegex(body, r'cta-primary interactive-lift"\s+data-invite-copy')
        self.assertIn('data-referral-verified="3"', body)
        self.assertIn("7 more to unlock The Data Engineering Interview Workbook", body)
        self.assertIn(f'href="/events/{self.event.public_id}/{self.event.slug}"', body)
        self.assertIn("data-referral-you", body)
        # The 10-invite rewards are not finished: honest "being prepared".
        self.assertIn("7 more · being prepared", body)
        self.assertNotIn("Staff:", body)

    def test_unconfirmed_and_unregistered_states(self) -> None:
        stranger = User.objects.create_user(username="s", email="s@example.com", password="x")
        body = self.signed_in(stranger).get(self.page).content.decode()
        self.assertIn('data-referral-link-state="not_registered"', body)
        _registration(self.campaign, "s@example.com", user=stranger, confirmed=False)
        body = self.signed_in(stranger).get(self.page).content.decode()
        self.assertIn('data-referral-link-state="unconfirmed"', body)
        self.assertNotIn("data-invite-copy", body)

    def test_unpublished_rewards_are_a_staff_preview_only(self) -> None:
        self.reward_set.published = False
        self.reward_set.save()
        body = self.signed_in().get(self.page).content.decode()
        self.assertNotIn("data-referral-rewards", body)
        staff = User.objects.create_user(
            username="staff", email="staff@example.com", password="x", is_staff=True
        )
        body = self.signed_in(staff).get(self.page).content.decode()
        self.assertIn("Preview: learners cannot see these rewards yet", body)
        self.assertIn("Staff: No file is uploaded yet. Not released yet.", body)

    def test_a_cohort_without_rewards_still_has_link_and_leaderboard(self) -> None:
        self.reward_set.delete()
        self.invite(2)
        body = self.signed_in().get(self.page).content.decode()
        self.assertIn('data-referral-link-state="can_invite"', body)
        self.assertNotIn("data-referral-rewards", body)
        self.assertIn('data-referral-verified="2"', body)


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
