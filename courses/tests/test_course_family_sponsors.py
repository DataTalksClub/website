"""Course-family sponsors: the events' sponsor block on the family landing page.

A family's ``courses.CourseSponsor`` links to the sponsor directory draw a
Sponsors chapter after the instructors, with the same markup the event page
uses (public/_event_sponsors.html) and each link's note under the heading.  A
family without sponsors draws no chapter at all.  The links are set through
the ``courses.sponsors.*`` management API (what ``dtc courses sponsors`` calls):
it replaces the list, refuses unknown sponsors and replays cleanly.
"""

import json
import uuid
from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.development_owner import bootstrap_development_owner
from accounts.studio_roles import MANAGE_API_CREDENTIALS
from core.bootstrap import RuntimeEnvironment
from core.models import Sponsor
from courses.models import Course, CourseSponsor, RegistrationCampaign
from management_auth.models import APIPrincipal
from management_auth.services import issue_credential_once
from test_support.course_catalog import make_cohort

PAI_SLUG = "production-ai-agents-generative-media"
GPU_NOTE = "GPU credits provided by Nebius through the Nebius AI Builder Program."


def _family(slug: str, title: str) -> Course:
    family = Course.objects.create(
        slug=slug,
        title=title,
        description="An overview of the course.",
        outcome="Ship a working system.",
        instructors=[{"name": "Ada Lovelace", "url": ""}],
    )
    start = timezone.localdate() + timedelta(days=40)
    cohort = make_cohort(family, start.year + 1, start_date=start)
    RegistrationCampaign.objects.create(slug=slug, title=title, current_course=cohort)
    return family


def _sponsors_section(body: str) -> str:
    section = body[body.index('class="family-chapter family-sponsors"') :]
    return section[: section.index("</section>")]


class CourseFamilySponsorsTests(TestCase):
    def setUp(self):
        self.nebius = Sponsor.objects.create(
            key="nebius",
            name="Nebius",
            url="https://nebius.com",
            lifecycle=Sponsor.Lifecycle.ACTIVE,
        )
        self.family = _family(PAI_SLUG, "Production AI Agents for Generative Media")
        self.other = _family("other-course", "Other Course")

    def test_sponsors_chapter_renders_the_event_sponsor_block(self):
        CourseSponsor.objects.create(
            course=self.family, sponsor=self.nebius, position=0, note=GPU_NOTE
        )

        response = self.client.get(reverse("course_family", args=[PAI_SLUG]))
        body = response.content.decode()
        section = _sponsors_section(body)

        self.assertIn('<h2 id="sponsors-heading">Sponsors</h2>', section)
        self.assertIn(f"<p>{GPU_NOTE}</p>", section)
        # The event page's block: the plate, linked out with rel="sponsored";
        # the heading names it, so no "Sponsored by" label.
        self.assertIn('<div class="event-sponsors">', section)
        self.assertIn('class="event-sponsor"', section)
        self.assertIn('href="https://nebius.com"', section)
        self.assertIn('rel="sponsored noopener noreferrer"', section)
        self.assertIn("Nebius", section)
        self.assertNotIn("Sponsored by", section)
        # After the instructors.
        self.assertLess(body.index('id="instructors-heading"'), body.index('id="sponsors-heading"'))

    def test_a_family_without_sponsors_draws_no_chapter(self):
        CourseSponsor.objects.create(course=self.family, sponsor=self.nebius, position=0)

        response = self.client.get(reverse("course_family", args=["other-course"]))

        self.assertNotContains(response, "family-sponsors")
        self.assertNotContains(response, 'id="sponsors-heading"')
        self.assertNotContains(response, "event-sponsor")


@override_settings(RUNTIME_ENVIRONMENT=RuntimeEnvironment.TEST)
class CourseSponsorsApiTests(TestCase):
    def setUp(self):
        bootstrap_development_owner(
            email="course-sponsors-owner@example.test",
            password="course-sponsors-owner-password-209",
            reset_password=False,
            allow_test=True,
        )
        human = APIPrincipal.objects.get(kind=APIPrincipal.Kind.HUMAN)
        issued = issue_credential_once(
            actor_principal=human,
            target_principal_id=human.id,
            name="Course sponsors actor",
            scopes=("courses.sponsors.read", "courses.sponsors.write"),
            idempotency_key="course-sponsors-actor",
            actor_permission=MANAGE_API_CREDENTIALS,
            created_by=human.user,
        )
        self.bearer = f"Bearer {issued.response['token']}"
        Sponsor.objects.create(
            key="nebius",
            name="Nebius",
            url="https://nebius.com",
            lifecycle=Sponsor.Lifecycle.ACTIVE,
        )
        self.family = _family(PAI_SLUG, "Production AI Agents for Generative Media")
        self.url = f"/api/v1/admin/courses/{PAI_SLUG}/sponsors"

    def _set(self, sponsors):
        return self.client.post(
            f"{self.url}/set",
            data=json.dumps({"sponsors": sponsors}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            HTTP_AUTHORIZATION=self.bearer,
        )

    def test_set_puts_nebius_on_production_ai_and_replays_cleanly(self):
        first = self._set([{"sponsor": "nebius", "note": GPU_NOTE}])
        self.assertEqual(first.status_code, 200, first.content)
        self.assertTrue(first.json()["changed"])
        self.assertEqual(
            first.json()["sponsors"][0],
            {
                "sponsor": "nebius",
                "name": "Nebius",
                "url": "https://nebius.com",
                "position": 0,
                "note": GPU_NOTE,
            },
        )
        again = self._set([{"sponsor": "nebius", "note": GPU_NOTE}])
        self.assertFalse(again.json()["changed"])

        read = self.client.get(self.url, HTTP_AUTHORIZATION=self.bearer)
        self.assertEqual(read.status_code, 200)
        self.assertEqual([item["sponsor"] for item in read.json()["sponsors"]], ["nebius"])

        response = self.client.get(reverse("course_family", args=[PAI_SLUG]))
        section = _sponsors_section(response.content.decode())
        self.assertIn("Nebius", section)
        self.assertIn(GPU_NOTE, section)

        cleared = self._set([])
        self.assertTrue(cleared.json()["changed"])
        self.assertFalse(CourseSponsor.objects.exists())

    def test_set_refuses_an_unknown_sponsor_or_course(self):
        unknown = self._set([{"sponsor": "nobody"}])
        self.assertEqual(unknown.status_code, 404)
        self.assertFalse(CourseSponsor.objects.exists())

        missing = self.client.get(
            "/api/v1/admin/courses/no-such-course/sponsors", HTTP_AUTHORIZATION=self.bearer
        )
        self.assertEqual(missing.status_code, 404)

    def test_a_token_without_the_scope_is_refused(self):
        response = self.client.get(self.url, HTTP_AUTHORIZATION="Bearer nope")
        self.assertIn(response.status_code, (401, 403))
