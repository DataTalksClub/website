from datetime import timedelta

from community_base.events.models import Event
from django.test import TestCase
from django.utils import timezone

from courses.models.cohort import RegistrationCampaign
from test_support.course_catalog import make_cohort, make_family


class PublicCatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        today = timezone.localdate()
        family = make_family("catalog-fixture", "Pipeline Engineering")
        cohort = make_cohort(family, today.year, start_date=today + timedelta(days=14))
        RegistrationCampaign.objects.create(
            slug="catalog-fixture", title=family.title, current_course=cohort
        )
        hidden = make_family("catalog-hidden", "Hidden course", visible=False)
        make_cohort(hidden, today.year)
        for public_id, status in ((91230, "upcoming"), (91231, "draft")):
            Event.objects.create(
                public_id=public_id,
                title=f"Catalog event {public_id}",
                slug=f"catalog-event-{public_id}",
                start_datetime=timezone.now() + timedelta(days=3),
                status=status,
            )

    def test_course_feed_uses_visible_families_and_native_registration(self):
        response = self.client.get("/api/catalog/courses.json")
        self.assertEqual(response.status_code, 200)
        items = {row["id"]: row for row in response.json()["items"]}
        entry = items["catalog-fixture"]
        self.assertEqual(entry["name"], "Pipeline Engineering")
        self.assertEqual(entry["registration_url"], "http://testserver/courses/catalog-fixture")
        self.assertEqual(entry["price"]["amount"], "0")
        self.assertNotIn("catalog-hidden", items)

    def test_event_feed_uses_public_event_pages_and_excludes_drafts(self):
        response = self.client.get("/api/catalog/events.json")
        self.assertEqual(response.status_code, 200)
        items = {row["id"]: row for row in response.json()["items"]}
        self.assertEqual(
            items["91230"]["registration_url"],
            "http://testserver/events/91230/catalog-event-91230",
        )
        self.assertNotIn("91231", items)

    def test_guide_shows_course_and_discovery_links(self):
        response = self.client.get("/for-agents")
        self.assertContains(response, "How Zoomcamps work")
        self.assertContains(response, "Pipeline Engineering")
        self.assertContains(response, "/api/catalog/courses.json")
        self.assertContains(response, "/api/catalog/events.json")
