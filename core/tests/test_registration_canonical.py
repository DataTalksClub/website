from django.urls import reverse

from courses.models import RegistrationCampaign
from courses.tests.registration_campaign_base import RegistrationCampaignBase


class RegistrationCanonicalTests(RegistrationCampaignBase):
    """A registration page's canonical is its course family page.

    It used to declare ``https://datatalks.club/register/<slug>``, a path the
    canonical host does not serve (404).  The family URL is the course's one
    public page, and the register page is noindex either way.
    """

    def setUp(self):
        super().setUp()
        # Saving a cohort files it under the family its slug names.
        self.family = self.course.course
        self.assertEqual(self.family.slug, "llm-zoomcamp")

    def test_registration_pages_point_their_canonical_at_the_course_family(self):
        # Two campaigns for one family, one with a slug of its own.
        for campaign_slug in ("llm-zoomcamp-waitlist", "ai-dev-tools"):
            campaign = RegistrationCampaign.objects.create(
                slug=campaign_slug,
                title=f"{campaign_slug} registration",
                current_course=self.course,
            )
            url = reverse("registration_campaign", kwargs={"campaign_slug": campaign.slug})

            for query in ("", "?utm_source=canonical-test"):
                with self.subTest(campaign_slug=campaign_slug, query=query):
                    response = self.client.get(f"{url}{query}")

                    self.assertEqual(response.status_code, 200)
                    self.assertContains(
                        response,
                        '<link rel="canonical" href="https://datatalks.club/courses/llm-zoomcamp">',
                        count=1,
                    )
                    self.assertEqual(response.content.count(b'<link rel="canonical"'), 1)
                    self.assertNotContains(response, "https://datatalks.club/register/")
                    self.assertNotContains(response, 'href="https://web.dtcdev.click/register/')
                    self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")

    def test_a_campaign_bound_only_by_a_cohort_registration_url_finds_its_family(self):
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])
        self.course.registration_url = "https://courses.datatalks.club/register/llm-zoomcamp/"
        self.course.save(update_fields=["registration_url"])

        response = self.client.get(
            reverse("registration_campaign", kwargs={"campaign_slug": self.campaign.slug})
        )

        self.assertContains(
            response,
            '<link rel="canonical" href="https://datatalks.club/courses/llm-zoomcamp">',
            count=1,
        )

    def test_a_campaign_that_is_no_familys_declares_no_register_canonical(self):
        campaign = RegistrationCampaign.objects.create(slug="verification-run", title="Verify")

        response = self.client.get(
            reverse("registration_campaign", kwargs={"campaign_slug": campaign.slug})
        )

        self.assertNotContains(response, "https://datatalks.club/register/")
