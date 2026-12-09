"""Course-family sponsors: the events' sponsor block on the family landing page.

A family's ``courses.CourseSponsor`` links to the sponsor directory draw a
Sponsors chapter after the instructors, with the same markup the event page
uses (public/_event_sponsors.html) and each link's note under the heading.  A
family without sponsors draws no chapter at all.  The reviewed-file importer
(scripts/prod/import_course_sponsors.py) puts Nebius on the Production AI
course and is safe to replay.
"""

import json
import tempfile
from datetime import timedelta
from pathlib import Path

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import Sponsor
from courses.models import Course, CourseSponsor, RegistrationCampaign
from scripts.prod import import_course_sponsors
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

    def test_importer_puts_nebius_on_production_ai_and_replays_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "course_sponsors.json"
            path.write_text(
                json.dumps({PAI_SLUG: [{"sponsor": "nebius", "note": GPU_NOTE}]}),
                encoding="utf-8",
            )
            dry = import_course_sponsors.run(path=path, apply=False)
            self.assertEqual(dry["would_update_slugs"], [PAI_SLUG])
            self.assertFalse(CourseSponsor.objects.exists())

            report = import_course_sponsors.run(path=path)
            self.assertEqual(report["updated"], 1)
            self.assertEqual(import_course_sponsors.run(path=path)["would_update"], 0)

        links = list(CourseSponsor.objects.filter(course=self.family))
        self.assertEqual([(link.sponsor.key, link.note) for link in links], [("nebius", GPU_NOTE)])
        self.assertFalse(CourseSponsor.objects.filter(course=self.other).exists())

        response = self.client.get(reverse("course_family", args=[PAI_SLUG]))
        section = _sponsors_section(response.content.decode())
        self.assertIn("Nebius", section)
        self.assertIn(GPU_NOTE, section)

    def test_importer_refuses_an_unknown_sponsor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "course_sponsors.json"
            path.write_text(json.dumps({PAI_SLUG: [{"sponsor": "nobody"}]}), encoding="utf-8")
            with self.assertRaises(import_course_sponsors.CourseSponsorImportFailure):
                import_course_sponsors.run(path=path)
        self.assertFalse(CourseSponsor.objects.exists())
