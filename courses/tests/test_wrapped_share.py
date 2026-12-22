import io
from datetime import datetime
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from community_base.events.models import Event
from community_base.events.models import EventRegistration as SiteRegistration
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from courses.models import (
    User,
    UserWrappedStatistics,
    WrappedShare,
    WrappedStatistics,
)
from courses.models.wrapped import WrappedShareCount
from courses.wrapped_statistics.calculator import calculate_wrapped_statistics
from courses.wrapped_statistics.share import share_card_tiles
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
            learning_in_public_count=2,
            faq_contributions_count=1,
            certificates_earned=1,
            rank=7,
            courses=[
                {
                    "title": "Zoomcamp",
                    "score": 900,
                    "course_slug": "zoomcamp",
                    "cohort_year": "2026",
                    "enrollment_id": 55,
                }
            ],
        )

    def create(self):
        self.client.force_login(self.user)
        return self.client.post(reverse("wrapped_share_create", args=[2026]))

    def share_url(self):
        share = WrappedShare.objects.get(user=self.user, revoked_at__isnull=True)
        return reverse("wrapped_shared", args=[2026, share.token])

    def test_partial_year_date_is_omitted_from_community_and_personal_pages(self):
        community = self.client.get(reverse("wrapped", args=[2026]))
        self.client.force_login(self.user)
        personal = self.client.get(reverse("user_wrapped", args=[2026, self.user.id]))

        self.assertContains(community, "Community highlights 2026")
        self.assertContains(personal, "Brave Otter")
        for page in (community, personal):
            self.assertNotContains(page, "So far in 2026")
            self.assertNotContains(page, "Final numbers arrive when the year closes")

    def test_nothing_is_public_until_the_member_opts_in(self):
        self.assertFalse(WrappedShare.objects.exists())
        self.client.force_login(self.user)
        page = self.client.get(reverse("user_wrapped", args=[2026, self.user.id]))
        self.assertContains(page, "Make Wrapped public")
        self.assertNotContains(page, "/s/")

    def test_signed_out_recipient_sees_the_personal_recap_and_social_metadata(self):
        self.create()
        self.client.logout()
        response = self.client.get(self.share_url())
        for detail in (
            "Brave Otter",
            "Zoomcamp",
            "Global rank",
            "<strong>#7</strong>",
            "<strong>12.5</strong>",
            "900 points",
            "Certificates",
            "Learning in public",
            "FAQ contributions",
            'content="noindex, nofollow"',
            'property="og:title"',
            'name="twitter:card" content="summary_large_image"',
            f'property="og:image" content="http://testserver{self.share_url()}/card.png"',
        ):
            self.assertContains(response, detail)
        for private in (
            "member@example.com",
            "/score-breakdown/",
            f"/wrapped/2026/{self.user.id}/",
            "Make Wrapped public",
            "Stop sharing",
            "So far in 2026",
        ):
            self.assertNotContains(response, private)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_card_is_a_full_size_png_with_the_headline_metrics(self):
        self.create()
        self.client.logout()
        card = self.client.get(self.share_url() + "/card.png")
        self.assertEqual(card["Content-Type"], "image/png")
        with Image.open(BytesIO(card.content)) as image:
            self.assertEqual((image.format, image.size), ("PNG", (1200, 630)))
        self.assertEqual(self.client.head(self.share_url() + "/card.png").status_code, 200)
        self.assertEqual(
            share_card_tiles(self.row),
            [
                ("12.5", "Hours learning"),
                ("900", "Total points"),
                ("1", "Certificates"),
                ("#7", "Global rank"),
            ],
        )
        self.assertIn("no-store", card.headers["Cache-Control"])

    def test_revoking_ends_the_link_and_resharing_mints_a_new_one(self):
        self.create()
        old_url = self.share_url()
        self.client.post(reverse("wrapped_share_revoke", args=[2026]))
        self.client.logout()
        self.assertEqual(self.client.get(old_url).status_code, 404)
        self.assertEqual(self.client.get(old_url + "/card.png").status_code, 404)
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

    def test_campaign_funnel_and_report(self):
        browser = "Mozilla/5.0 Chrome/131.0.0.0"
        self.create()
        self.create()
        share_url = self.share_url()

        personal = self.client.get(reverse("user_wrapped", args=[2026, self.user.id]))
        for channel, host in (("x", "x.com"), ("linkedin", "www.linkedin.com")):
            click_url = reverse("wrapped_share_click", args=[2026, channel])
            self.assertContains(personal, f'href="{click_url}"')
            result = self.client.get(click_url, HTTP_USER_AGENT=browser)
            self.assertEqual(result.status_code, 302)
            self.assertIn("no-store", result["Cache-Control"])
            target = urlsplit(result["Location"])
            self.assertEqual(target.hostname, host)
            landing = parse_qs(target.query)["url"][0]
            self.assertEqual(landing, f"http://testserver{share_url}?via={channel}")
            with self.subTest(channel=channel):
                anonymous = self.client_class()
                play = anonymous.get(landing, HTTP_USER_AGENT=browser)
                self.assertContains(
                    play, f'<link rel="canonical" href="http://testserver{share_url}">'
                )
                self.assertContains(
                    play,
                    f'property="og:image" content="http://testserver{share_url}/card.png?via={channel}"',
                )
                tagged_png = anonymous.get(
                    share_url + f"/card.png?via={channel}&download=1", HTTP_USER_AGENT=browser
                )
                self.assertEqual(tagged_png["Content-Type"], "image/png")

        anonymous = self.client_class()
        anonymous.get(share_url, HTTP_USER_AGENT=browser)
        anonymous.get(share_url + "?via=unknown", HTTP_USER_AGENT=browser)
        png = anonymous.get(
            share_url + "/card.png?download=1",
            HTTP_SEC_FETCH_DEST="document",
            HTTP_USER_AGENT=browser,
        )
        self.assertEqual(png["Content-Disposition"], 'attachment; filename="dtc-wrapped-2026.png"')
        self.assertEqual(png["Content-Type"], "image/png")

        self.client.post(reverse("wrapped_share_revoke", args=[2026]))
        self.client.post(reverse("wrapped_share_revoke", args=[2026]))
        self.assertEqual(anonymous.get(share_url, HTTP_USER_AGENT=browser).status_code, 404)
        self.assertEqual(
            anonymous.get(share_url + "/card.png", HTTP_USER_AGENT=browser).status_code, 404
        )

        totals = dict(
            ((metric, channel), count)
            for metric, channel, count in WrappedShareCount.objects.values_list(
                "metric", "channel", "count"
            )
        )
        self.assertEqual(
            totals,
            {
                ("click", "x"): 1,
                ("click", "linkedin"): 1,
                ("play", "x"): 1,
                ("play", "linkedin"): 1,
                ("play", "direct"): 2,
                ("download", "x"): 1,
                ("download", "linkedin"): 1,
                ("download", "direct"): 1,
            },
        )
        output = io.StringIO()
        call_command("wrapped_share_totals", 2026, stdout=output)
        self.assertIn("Public links created: 1", output.getvalue())
        self.assertIn("Public links stopped: 1", output.getvalue())
        self.assertEqual(output.getvalue().splitlines()[-1].split(), ["Total", "2", "3", "4"])

    def test_click_retry_counts_once_and_a_distinct_activation_still_counts(self):
        self.create()
        browser = "Mozilla/5.0 Chrome/131.0.0.0"
        click = reverse("wrapped_share_click", args=[2026, "linkedin"])
        first = {"action": "a5bc71dd-c869-4016-96ac-33364b3c803b"}
        next_click = {"action": "51e6d69d-cf8c-4950-acee-ac51555b8e4a"}

        self.client.get(click, first, HTTP_USER_AGENT=browser, HTTP_SEC_PURPOSE="prefetch")
        initial = self.client.get(click, first, HTTP_USER_AGENT=browser)
        retry = self.client.get(click, first, HTTP_USER_AGENT=browser)
        self.assertEqual(initial.status_code, 302)
        self.assertEqual(initial["Location"], retry["Location"])
        self.assertEqual(WrappedShareCount.objects.get(metric="click", channel="linkedin").count, 1)
        self.client.get(click, next_click, HTTP_USER_AGENT=browser)
        self.assertEqual(WrappedShareCount.objects.get(metric="click", channel="linkedin").count, 2)

    def test_counters_exclude_previews_prefetch_head_and_denied_requests(self):
        self.create()
        browser = "Mozilla/5.0 Chrome/131.0.0.0"
        click = reverse("wrapped_share_click", args=[2026, "x"])
        share = self.share_url()
        card = share + "/card.png"
        self.assertEqual(self.client.head(click, HTTP_USER_AGENT=browser).status_code, 302)
        self.assertEqual(
            self.client.get(
                click, HTTP_SEC_PURPOSE="prefetch;prerender", HTTP_USER_AGENT=browser
            ).status_code,
            302,
        )
        self.client.logout()
        self.assertEqual(self.client.get(click, HTTP_USER_AGENT=browser).status_code, 302)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(click, HTTP_USER_AGENT=browser).status_code, 404)
        self.client.logout()

        self.assertEqual(self.client.head(share, HTTP_USER_AGENT=browser).status_code, 200)
        self.assertEqual(self.client.head(card, HTTP_USER_AGENT=browser).status_code, 200)
        for url in (share, card):
            self.assertEqual(self.client.get(url, HTTP_USER_AGENT="LinkedInBot").status_code, 200)
            self.assertEqual(
                self.client.get(url, HTTP_PURPOSE="prefetch", HTTP_USER_AGENT=browser).status_code,
                200,
            )
        self.assertEqual(
            self.client.get(card, HTTP_SEC_FETCH_DEST="image", HTTP_USER_AGENT=browser).status_code,
            200,
        )
        self.assertFalse(WrappedShareCount.objects.exists())

    def test_share_survives_recalculation(self):
        self.create()
        url = self.share_url()
        UserWrappedStatistics.objects.all().delete()
        UserWrappedStatistics.objects.create(
            wrapped=self.stats, user=self.user, display_name="Brave Otter"
        )
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 200)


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
