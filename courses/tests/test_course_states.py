"""One course state per family, derived from dates, read by every surface.

The rules live in ``courses/course_state.py`` (owner-approved design,
2026-12-09).  The unit tests pin the state matrix; the page tests pin what each
surface renders from it: the family hero and its actions, the title and h1,
the join cards, the archive rows, a cohort page's closing panel, a self-paced
cohort page, and the ``/courses`` catalogue card.
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from courses.course_state import (
    BETWEEN,
    LIVE_RUNNING,
    SELF_PACED_ONLY,
    UPCOMING_ANNOUNCED,
    course_date,
    family_course_state,
    family_heading,
    family_seo_title,
)
from courses.models import (
    Cohort,
    Course,
    Homework,
    Project,
    RegistrationCampaign,
)
from courses.models.cohort import CurriculumFormat, DeliveryMode
from courses.models.shared_curriculum import SharedCurriculum, SharedModule

TODAY = date(2026, 12, 9)

SEO_TITLE = (
    "LLM Zoomcamp 2026: Free LLM Engineering Course, "
    "Syllabus, Dates and Registration — DataTalks.Club"
)


def cohort(pk, year, *, start=None, end=None, finished=False, mode="live", visible=True):
    return SimpleNamespace(
        pk=pk,
        id=pk,
        identifier=str(year) if mode == "live" else "self-paced",
        year=year,
        start_date=start,
        end_date=end,
        finished=finished,
        delivery_mode=mode,
        visible=visible,
    )


class CourseStateMatrixTests(SimpleTestCase):
    def test_a_started_cohort_with_an_open_deadline_is_running(self):
        running = cohort(1, 2026, start=date(2026, 9, 14), end=date(2027, 1, 25))

        state = family_course_state([running], TODAY, last_deadlines={1: date(2027, 1, 25)})

        self.assertEqual(state.state, LIVE_RUNNING)
        self.assertEqual(
            state.hero_line, "The 2026 cohort is running. Week 13 of 19. You can still join."
        )
        self.assertEqual(state.primary_label, "Join the 2026 cohort")
        self.assertEqual(state.secondary_label, "Browse the program")

    def test_an_announced_start_is_upcoming(self):
        upcoming = cohort(2, 2027, start=date(2027, 1, 18))
        old = cohort(1, 2026, start=date(2026, 1, 12), end=date(2026, 5, 11), finished=True)

        state = family_course_state([upcoming, old], TODAY, last_deadlines={})

        self.assertEqual(state.state, UPCOMING_ANNOUNCED)
        self.assertTrue(state.starts_soon)
        self.assertEqual(
            state.hero_line, "Next cohort starts Mon 18 Jan 2027. Registration is open."
        )
        self.assertEqual(state.primary_label, "Register for the 2027 cohort")
        self.assertEqual(state.secondary_label, "")

    def test_a_distant_announced_start_still_offers_self_paced_now(self):
        upcoming = cohort(2, 2027, start=date(2027, 6, 1))
        old = cohort(1, 2026, start=date(2026, 1, 12), end=date(2026, 5, 11), finished=True)

        state = family_course_state([upcoming, old], TODAY, last_deadlines={})

        self.assertEqual(state.state, UPCOMING_ANNOUNCED)
        self.assertFalse(state.starts_soon)
        self.assertEqual(state.primary_label, "Register for the 2027 cohort")
        self.assertEqual(state.secondary_label, "Start self-paced now")

    def test_a_cohort_past_its_last_project_deadline_is_over_whatever_its_flags_say(self):
        # AI Dev Tools 2026 on prod: not marked finished, but the last peer
        # review closed on Nov 24.  It is not "next", and not running.
        ended = cohort(1, 2026, start=date(2026, 8, 31), end=date(2026, 11, 24))

        state = family_course_state([ended], TODAY, last_deadlines={1: date(2026, 11, 24)})

        self.assertEqual(state.state, BETWEEN)
        self.assertEqual(state.ended_cohort, ended)
        self.assertEqual(state.ended_line, "2026 cohort ended Tue 24 Nov 2026")
        self.assertEqual(
            state.hero_line,
            "No live cohort right now. Start self-paced today and we'll move you into "
            "the next cohort when it's announced.",
        )
        self.assertEqual(state.primary_label, "Start self-paced")
        self.assertEqual(state.secondary_label, "Notify me about the next cohort")

    def test_the_last_deadline_decides_not_the_end_date(self):
        # The end date passed but a peer review is still open: still running.
        live = cohort(1, 2026, start=date(2026, 8, 24), end=date(2026, 12, 1))

        state = family_course_state([live], TODAY, last_deadlines={1: date(2026, 12, 21)})

        self.assertEqual(state.state, LIVE_RUNNING)

    def test_a_newest_self_paced_edition_means_no_live_cohort_is_planned(self):
        self_paced = cohort(3, 2026, mode="self_paced")
        old = cohort(1, 2025, finished=True)

        state = family_course_state([self_paced, old], TODAY, last_deadlines={})

        self.assertEqual(state.state, SELF_PACED_ONLY)
        self.assertEqual(state.hero_line, "This course is self-paced. All materials are open.")
        self.assertEqual(state.primary_label, "Start self-paced")
        self.assertEqual(state.secondary_label, "")

    def test_past_editions_list_every_ended_live_cohort_newest_first(self):
        editions = [
            cohort(1, 2024, start=date(2024, 6, 17), end=date(2024, 10, 14), finished=True),
            cohort(2, 2026, start=date(2026, 6, 8), end=date(2026, 9, 17), finished=True),
        ]

        state = family_course_state(editions, TODAY, last_deadlines={2: date(2026, 9, 17)})

        self.assertEqual([edition.year for edition in state.past_editions], ["2026", "2024"])
        self.assertEqual(state.past_editions[0].ended_words, "ended Thu 17 Sep 2026")

    def test_titles_carry_a_year_only_while_a_cohort_runs_or_is_announced(self):
        running = family_course_state(
            [cohort(1, 2026, start=date(2026, 9, 14), end=date(2027, 1, 25))],
            TODAY,
            last_deadlines={},
        )
        between = family_course_state(
            [cohort(1, 2026, start=date(2026, 6, 8), finished=True)], TODAY, last_deadlines={}
        )
        self_paced = family_course_state(
            [cohort(3, 2026, mode="self_paced")], TODAY, last_deadlines={}
        )

        self.assertEqual(family_seo_title(SEO_TITLE, "fallback", running), SEO_TITLE)
        self.assertEqual(
            family_seo_title(SEO_TITLE, "fallback", between),
            "LLM Zoomcamp: Free LLM Engineering Course, Syllabus and Registration — DataTalks.Club",
        )
        self.assertEqual(
            family_seo_title(SEO_TITLE, "fallback", self_paced),
            "LLM Zoomcamp: Free LLM Engineering Course, Self-Paced Syllabus and Materials"
            " — DataTalks.Club",
        )
        self.assertEqual(family_heading("MLOps Zoomcamp 2025", "MLOps Zoomcamp"), "MLOps Zoomcamp")
        self.assertEqual(family_heading("", "MLOps Zoomcamp"), "MLOps Zoomcamp")

    def test_one_date_style(self):
        self.assertEqual(course_date(date(2027, 1, 25)), "Mon 25 Jan 2027")
        self.assertEqual(course_date(datetime(2027, 1, 25, 12, tzinfo=UTC)), "Mon 25 Jan 2027")


def _hero(body: str) -> str:
    start = body.index('class="registration-hero-body')
    return body[start : body.index('class="course-hero-art"', start)]


def _title(body: str) -> str:
    start = body.index("<title>") + len("<title>")
    return " ".join(body[start : body.index("</title>", start)].split())


def _h1(body: str) -> str:
    start = body.index('<h1 id="family-heading"')
    start = body.index(">", start) + 1
    return body[start : body.index("</h1>", start)].strip()


class FamilyPageStateTests(TestCase):
    """The family page per state, for an anonymous reader."""

    def setUp(self):
        self.today = timezone.localdate()

    def family(self, slug, title, *, seo_year=2026):
        family = Course.objects.create(
            slug=slug,
            title=title,
            github_repo_url=f"https://github.com/example/{slug}",
            seo_title=(
                f"{title} {seo_year}: Free Course, Syllabus, Dates and Registration"
                " — DataTalks.Club"
            ),
            seo_heading=f"{title} {seo_year}",
        )
        RegistrationCampaign.objects.create(slug=slug, title=title)
        return family

    def live_cohort(self, family, year, *, start, end=None, finished=False, deadline=None):
        cohort = Cohort.objects.create(
            course=family,
            slug=f"{family.slug}-{year}",
            identifier=str(year),
            year=year,
            title=f"{family.title} {year}",
            description="",
            start_date=start,
            end_date=end,
            finished=finished,
            registration_url=f"https://courses.datatalks.club/register/{family.slug}/",
        )
        if deadline is not None:
            when = datetime.combine(deadline, datetime.min.time(), tzinfo=UTC).replace(hour=23)
            Project.objects.create(
                course=cohort,
                slug=f"{cohort.slug}-project",
                title="Project",
                submission_due_date=when - timedelta(days=7),
                peer_review_due_date=when,
            )
        return cohort

    def get(self, family):
        response = self.client.get(reverse("course_family", args=[family.slug]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_running(self):
        family = self.family("ml-zoomcamp", "ML Zoomcamp")
        start = self.today - timedelta(days=7 * 12)
        self.live_cohort(
            family,
            2026,
            start=start,
            end=start + timedelta(days=7 * 19),
            deadline=start + timedelta(days=7 * 19),
        )

        body = self.get(family)
        hero = _hero(body)

        self.assertIn("The 2026 cohort is running. Week 13 of 19. You can still join.", hero)
        self.assertIn(">Join the 2026 cohort</a>", hero)
        self.assertIn('href="#register"', hero)
        self.assertIn(">Browse the program</a>", hero)
        self.assertIn('href="#course-program"', hero)
        self.assertNotIn("Next cohort", hero)
        self.assertEqual(_h1(body), "ML Zoomcamp")
        self.assertTrue(_title(body).startswith("ML Zoomcamp 2026: "))
        # The registration section names the same decision.
        self.assertIn("Join the 2026 cohort</h2>", body)

    def test_upcoming(self):
        family = self.family("de-zoomcamp", "Data Engineering Zoomcamp", seo_year=2027)
        self.live_cohort(family, 2027, start=self.today + timedelta(days=40))
        self.live_cohort(
            family,
            2026,
            start=date(2026, 1, 12),
            end=date(2026, 5, 11),
            finished=True,
            deadline=date(2026, 5, 11),
        )

        body = self.get(family)
        hero = _hero(body)

        starts = course_date(self.today + timedelta(days=40))
        self.assertIn(f"Next cohort starts {starts}. Registration is open.", hero)
        self.assertIn(">Register for the 2027 cohort</a>", hero)
        self.assertNotIn("Start self-paced now", hero)
        self.assertEqual(_h1(body), "Data Engineering Zoomcamp")
        self.assertTrue(_title(body).startswith("Data Engineering Zoomcamp 2027: "))

    def test_upcoming_far_away_keeps_start_self_paced_now(self):
        family = self.family("mlops-zoomcamp", "MLOps Zoomcamp", seo_year=2027)
        self.live_cohort(family, 2027, start=self.today + timedelta(days=120))

        body = self.get(family)
        hero = _hero(body)

        self.assertIn(">Register for the 2027 cohort</a>", hero)
        self.assertIn(">Start self-paced now</a>", hero)

    def test_between_with_an_ended_cohort_that_is_not_next(self):
        family = self.family("ai-dev-tools-zoomcamp", "AI Dev Tools Zoomcamp")
        # Not marked finished, end date and last peer review past: over.
        ended = self.live_cohort(
            family,
            2026,
            start=self.today - timedelta(days=100),
            end=self.today - timedelta(days=15),
            deadline=self.today - timedelta(days=15),
        )

        body = self.get(family)
        hero = _hero(body)

        self.assertIn(
            "No live cohort right now. Start self-paced today and we&#x27;ll move you "
            "into the next cohort when it&#x27;s announced.",
            hero,
        )
        self.assertIn(">Start self-paced</a>", hero)
        # "Notify me about the next cohort" is said once on the page, on the
        # live-cohort card -- not in the hero, and never with "Just".
        self.assertNotIn("otify me", hero)
        self.assertNotIn("Just notify", body)
        self.assertEqual(body.count(">Notify me about the next cohort</a>"), 1)
        self.assertNotIn("Next cohort", hero)
        self.assertNotIn("2026 cohort", hero)
        self.assertNotIn("2026", _title(body))
        self.assertEqual(_h1(body), "AI Dev Tools Zoomcamp")
        # The ended cohort is a "Previous cohorts" year pill, never "next".
        self.assertIn("Previous cohorts</h2>", body)
        archive = reverse("cohort", args=[family.slug, ended.identifier])
        pills = body[body.index('class="filter-pills family-past-cohorts"') :]
        self.assertIn(f'href="{archive}"', pills[: pills.index("</ul>")])
        # The cohort card says none is announced and offers the notify form.
        self.assertIn("Next cohort not announced yet", body)

    def test_self_paced_only(self):
        family = self.family("mlops-zoomcamp", "MLOps Zoomcamp", seo_year=2025)
        self.live_cohort(family, 2025, start=date(2025, 5, 5), finished=True)
        Cohort.objects.create(
            course=family,
            slug="mlops-zoomcamp-self-paced",
            identifier="self-paced",
            year=2026,
            title="MLOps Zoomcamp (self-paced)",
            description="",
            delivery_mode=DeliveryMode.SELF_PACED,
            registration_url="https://courses.datatalks.club/register/mlops-zoomcamp/",
        )

        body = self.get(family)
        hero = _hero(body)

        self.assertIn("This course is self-paced. All materials are open.", hero)
        self.assertIn(">Start self-paced</a>", hero)
        self.assertNotIn("cta-secondary", hero)
        self.assertEqual(_h1(body), "MLOps Zoomcamp")
        title = _title(body)
        self.assertNotIn("2025", title)
        self.assertNotIn("Dates", title)
        # No cohort card for a course with no live cohort planned.
        self.assertNotIn("family-register-cohort", body)

    def test_an_application_course_keeps_its_curated_hero(self):
        family = self.family("genmedia", "Production AI Agents")
        running = self.live_cohort(
            family,
            2026,
            start=self.today - timedelta(days=20),
            end=self.today + timedelta(days=18),
            deadline=self.today + timedelta(days=60),
        )
        RegistrationCampaign.objects.filter(slug=family.slug).update(
            requires_approval=True, current_course=running, edition_label="First cohort"
        )
        Cohort.objects.filter(pk=running.pk).update(requires_registration_approval=True)

        body = self.get(family)
        hero = _hero(body)

        self.assertEqual(_h1(body), "Production AI Agents 2026")
        self.assertIn("ends", hero)
        self.assertNotIn("Running now", hero)
        self.assertNotIn("You can still join", hero)
        self.assertIn("Apply for this course", hero)
        # An approval gate stands alone until the reader registers: no
        # start-now route beside the application (owner, 2026-12-11).
        self.assertNotIn("Start module 1", hero)


class CohortPageStateTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        RegistrationCampaign.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp")

    def make(self, year, *, start, deadline, **fields):
        cohort = Cohort.objects.create(
            course=self.family,
            slug=f"ml-zoomcamp-{year}",
            identifier=str(year),
            year=year,
            title=f"Machine Learning Zoomcamp {year}",
            description="",
            start_date=start,
            registration_url="https://courses.datatalks.club/register/ml-zoomcamp/",
            **fields,
        )
        Homework.objects.create(
            course=cohort,
            slug=f"{cohort.slug}-hw1",
            title="Homework 1",
            due_date=datetime.combine(deadline, datetime.min.time(), tzinfo=UTC),
        )
        return cohort

    def test_a_running_cohort_is_never_closed(self):
        self.make(
            2026, start=self.today - timedelta(days=30), deadline=self.today + timedelta(days=5)
        )

        body = self.client.get(reverse("cohort", args=["ml-zoomcamp", "2026"])).content.decode()

        self.assertNotIn("This edition is closed", body)
        self.assertNotIn("Register for the next edition", body)
        self.assertIn("Join the 2026 cohort", body)
        self.assertIn("The 2026 cohort is running.", body)

    def test_an_ended_cohort_offers_the_familys_next_step(self):
        self.make(
            2025,
            start=date(2025, 9, 1),
            deadline=date(2026, 2, 9),
            finished=True,
        )
        self.make(
            2027, start=self.today + timedelta(days=30), deadline=self.today + timedelta(days=60)
        )

        body = self.client.get(reverse("cohort", args=["ml-zoomcamp", "2025"])).content.decode()

        self.assertIn("This edition is closed.", body)
        self.assertIn("Register for the 2027 cohort", body)


class SelfPacedCohortPageTests(TestCase):
    def setUp(self):
        self.family = Course.objects.create(slug="mlops-zoomcamp", title="MLOps Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="mlops-zoomcamp-self-paced",
            identifier="self-paced",
            year=2026,
            title="MLOps Zoomcamp (self-paced)",
            description="",
            delivery_mode=DeliveryMode.SELF_PACED,
            curriculum_format=CurriculumFormat.SHARED,
            registration_url="https://courses.datatalks.club/register/mlops-zoomcamp/",
        )
        RegistrationCampaign.objects.create(slug="mlops-zoomcamp", title="MLOps Zoomcamp")
        curriculum = SharedCurriculum.objects.create(course=self.family)
        SharedModule.objects.create(
            curriculum=curriculum, position=1, slug="01-intro", title="Introduction"
        )
        SharedModule.objects.create(
            curriculum=curriculum,
            position=2,
            slug="02-experiment-tracking",
            title="Experiment tracking",
        )

    def test_the_self_paced_page_lists_the_shared_modules_and_no_cohort_tabs(self):
        body = self.client.get(
            reverse("cohort", args=["mlops-zoomcamp", "self-paced"])
        ).content.decode()

        self.assertNotIn("There is no module curriculum available", body)
        # Never "closed": its way in is the first module.
        self.assertNotIn("This edition is closed", body)
        self.assertIn("Start module 1", body)
        self.assertIn(
            f'href="{reverse("shared_module", args=["mlops-zoomcamp", "01-intro"])}"', body
        )
        self.assertIn("Experiment tracking", body)
        for tab in (
            "Course leaderboard",
            "Course dashboard",
            "Project submissions",
            "Calendar feed",
        ):
            self.assertNotIn(tab, body)
        # A signed-out reader has no destination of their own: no row at all,
        # never an empty one.
        self.assertNotIn('class="cohort-tabs"', body)


class CatalogStateLabelTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()

    def test_each_card_states_its_family_state(self):
        running = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp")
        Cohort.objects.create(
            course=running,
            slug="ml-zoomcamp-2026",
            identifier="2026",
            year=2026,
            title="ML Zoomcamp 2026",
            description="",
            start_date=self.today - timedelta(days=30),
            end_date=self.today + timedelta(days=30),
        )
        self_paced = Course.objects.create(slug="mlops-zoomcamp", title="MLOps Zoomcamp")
        Cohort.objects.create(
            course=self_paced,
            slug="mlops-zoomcamp-self-paced",
            identifier="self-paced",
            year=2026,
            title="MLOps Zoomcamp (self-paced)",
            description="",
            delivery_mode=DeliveryMode.SELF_PACED,
        )

        body = self.client.get(reverse("course_list")).content.decode()

        self.assertIn("<span>Live cohort running</span>", body)
        self.assertIn("<span>Self-paced</span>", body)
        self.assertNotIn("Live cohort or self-paced", body)
