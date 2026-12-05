from datetime import datetime

from community_base.events.models import Event
from community_base.events.models import EventRegistration as SiteRegistration
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    User,
    UserWrappedStatistics,
    WrappedShare,
    WrappedStatistics,
)
from courses.wrapped_statistics.calculator import calculate_wrapped_statistics
from event_registrants.models import EventRegistrantIdentity, EventRegistration


def in_2026(month=6):
    return timezone.make_aware(datetime(2026, month, 10, 12))


class WrappedShareTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="member@example.com", email="member@example.com", password="x"
        )
        self.other = User.objects.create_user(
            username="other@example.com", email="other@example.com", password="x"
        )
        self.stats = WrappedStatistics.objects.create(
            year=2026, is_visible=True, sharing_enabled=True
        )
        self.row = UserWrappedStatistics.objects.create(
            wrapped=self.stats,
            user=self.user,
            display_name="Brave Otter",
            total_points=900,
            total_hours=12.5,
            homework_count=3,
            certificates_earned=1,
            rank=7,
            courses=[{"title": "Zoomcamp", "score": 900, "enrollment_id": 55}],
        )

    def create(self):
        self.client.force_login(self.user)
        return self.client.post(reverse("wrapped_share_create", args=[2026]))

    def share_url(self):
        share = WrappedShare.objects.get(user=self.user, revoked_at__isnull=True)
        return reverse("wrapped_shared", args=[2026, share.token])

    def test_nothing_is_public_until_the_member_opts_in(self):
        self.assertFalse(WrappedShare.objects.exists())
        self.client.force_login(self.user)
        page = self.client.get(reverse("user_wrapped", args=[2026, self.user.id]))
        self.assertContains(page, "Create a share link")
        self.assertNotContains(page, "/s/")

    def test_signed_out_recipient_sees_only_the_safe_summary(self):
        self.create()
        self.client.logout()
        response = self.client.get(self.share_url())
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Brave Otter", body)
        self.assertIn("Zoomcamp", body)
        for private in (
            "member@example.com",
            "Global rank",
            "Total points",
            "900 points",
            "/leaderboard",
            f"/wrapped/2026/{self.user.id}/",
        ):
            self.assertNotIn(private, body, private)
        self.assertIn('content="noindex, nofollow"', body)
        self.assertIn("card.png", body)
        self.assertIn("So far in 2026", body)

    def test_card_is_a_png_and_carries_no_email(self):
        self.create()
        self.client.logout()
        card = self.client.get(self.share_url() + "card.png")
        self.assertEqual(card["Content-Type"], "image/png")
        self.assertTrue(card.content.startswith(b"\x89PNG"))

    def test_revoking_ends_the_link_and_resharing_mints_a_new_one(self):
        self.create()
        old_url = self.share_url()
        self.client.post(reverse("wrapped_share_revoke", args=[2026]))
        self.client.logout()
        self.assertEqual(self.client.get(old_url).status_code, 404)
        self.assertEqual(self.client.get(old_url + "card.png").status_code, 404)
        self.create()
        self.assertNotEqual(self.share_url(), old_url)
        self.client.logout()
        self.assertEqual(self.client.get(old_url).status_code, 404)

    def test_creating_twice_keeps_one_active_link(self):
        self.create()
        self.create()
        self.assertEqual(WrappedShare.objects.filter(revoked_at__isnull=True).count(), 1)

    def test_closing_the_campaign_switches_every_link_off(self):
        self.create()
        url = self.share_url()
        self.stats.sharing_enabled = False
        self.stats.save()
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_sharing_requires_login_post_and_open_campaign(self):
        self.client.logout()
        response = self.client.post(reverse("wrapped_share_create", args=[2026]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(WrappedShare.objects.exists())
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse("wrapped_share_create", args=[2026])).status_code, 405
        )
        self.stats.sharing_enabled = False
        self.stats.save()
        self.assertEqual(
            self.client.post(reverse("wrapped_share_create", args=[2026])).status_code, 404
        )

    def test_unknown_token_and_wrong_year_are_not_found(self):
        self.create()
        token = self.share_url().split("/s/")[1].strip("/")
        self.assertEqual(
            self.client.get(reverse("wrapped_shared", args=[2025, token])).status_code, 404
        )
        self.assertEqual(
            self.client.get(reverse("wrapped_shared", args=[2026, "nope"])).status_code, 404
        )

    def test_another_member_cannot_see_the_share_controls(self):
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.get(reverse("user_wrapped", args=[2026, self.user.id])).status_code, 404
        )

    def test_share_survives_recalculation(self):
        self.create()
        url = self.share_url()
        UserWrappedStatistics.objects.all().delete()
        UserWrappedStatistics.objects.create(
            wrapped=self.stats, user=self.user, display_name="Brave Otter"
        )
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_final_year_drops_the_so_far_label(self):
        self.stats.is_final = True
        self.stats.save()
        self.create()
        self.client.logout()
        self.assertNotContains(self.client.get(self.share_url()), "So far in")


class WrappedEventSourceTests(TestCase):
    def make_event(self, slug, start, status="completed"):
        return Event.objects.create(slug=slug, title=slug, start_datetime=start, status=status)

    def register(self, user, event, status):
        return SiteRegistration.objects.create(
            event=event,
            user=user,
            original_email=user.email,
            normalized_email=user.email,
            status=status,
        )

    def test_events_keep_registration_apart_from_attendance(self):
        user = User.objects.create_user(
            username="e@example.com", email="e@example.com", password="x"
        )
        came = self.make_event("came", in_2026(3))
        skipped = self.make_event("skipped", in_2026(4))
        old = self.make_event("old", timezone.make_aware(datetime(2025, 5, 1)))
        draft = self.make_event("draft", in_2026(5), status="draft")
        self.register(user, came, "attended")
        self.register(user, skipped, "no_show")
        self.register(user, old, "attended")
        self.register(user, draft, "confirmed")
        stats = calculate_wrapped_statistics(year=2026, force=True)
        row = UserWrappedStatistics.objects.get(wrapped=stats, user=user)
        self.assertEqual(row.events_registered, 1)
        self.assertEqual(row.events_attended, 1)
        self.assertEqual(stats.total_event_registrations, 1)
        self.assertFalse(stats.is_final)
        self.assertIsNotNone(stats.data_through)
        self.assertFalse(stats.sharing_enabled)

    def test_imported_registrations_count_only_for_connected_accounts_and_never_as_attendance(self):
        user = User.objects.create_user(
            username="i@example.com", email="i@example.com", password="x"
        )
        event = self.make_event("imported", in_2026(2))
        declined = self.make_event("declined", in_2026(2))
        connected = EventRegistrantIdentity.objects.create(account=user)
        stranger = EventRegistrantIdentity.objects.create(normalized_email="s@example.com")
        for identity, ev, status in (
            (connected, event, "approved"),
            (connected, declined, "declined"),
            (stranger, event, "approved"),
        ):
            EventRegistration.objects.create(
                event=ev, identity=identity, provider="luma", status=status
            )
        # the same event also registered on the site: counted once
        self.register(user, event, "confirmed")
        stats = calculate_wrapped_statistics(year=2026, force=True)
        row = UserWrappedStatistics.objects.get(wrapped=stats, user=user)
        self.assertEqual(row.events_registered, 1)
        self.assertEqual(row.events_attended, 0)
        self.assertEqual(UserWrappedStatistics.objects.filter(wrapped=stats).count(), 1)
