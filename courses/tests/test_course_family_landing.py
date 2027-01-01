import importlib
import re
from datetime import timedelta
from pathlib import Path

from django.contrib import admin
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from courses.course_page_content import schedule_date
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    CourseRegistration,
    DeliveryMode,
    Enrollment,
    Homework,
    ProjectRepoEnrichment,
    ProjectSubmission,
    RegistrationCampaign,
    SharedCurriculum,
    SharedModule,
    User,
)
from courses.services.viewer_state import viewer_snapshot
from courses.views.course_page_context import (
    FAMILY_GALLERY_PREVIEW_LIMIT,
    FAMILY_SHOWCASE_POOL,
    showcase_pick,
)
from test_support.cache_calls import count_cache_calls
from test_support.course_catalog import make_cohort


class CourseFamilyLandingTests(TestCase):
    def setUp(self):
        self.family = Course.objects.create(
            slug="practical-course",
            title="Practical Course",
            starting_point="You have a dataset and a question.",
            prerequisites="You can write Python and use the command line.",
            progression=[
                {
                    "heading": "I have a dataset and a question",
                    "description": "I want to turn raw information into a useful answer.",
                },
                {
                    "heading": "I build and evaluate a model",
                    "description": "I prepare data, train a model, and test its predictions.",
                },
                {
                    "heading": "I publish a prediction service",
                    "description": "I deploy a working project that other people can use.",
                },
            ],
            outcome="Build and publish a useful prediction service.",
            github_repo_url="https://github.com/example/practical-course",
        )
        # A cohort that is running: started, its project still open
        # (courses/course_state.py), whatever day the suite runs on.
        today = timezone.localdate()
        self.cohort = make_cohort(
            self.family, 2026, project_count=1, start_date=today - timedelta(days=30)
        )
        self.project = self.cohort.project_set.get()
        self.project.title = "Attempt 1"
        self.project.submission_due_date = timezone.now() + timedelta(days=20)
        self.project.peer_review_due_date = timezone.now() + timedelta(days=27)
        self.project.save(update_fields=["title", "submission_due_date", "peer_review_due_date"])
        self.curriculum = SharedCurriculum.objects.create(course=self.family)
        for position, title in enumerate(
            ["Prepare the data", "Train a model", "Evaluate predictions", "Deploy the service"]
        ):
            SharedModule.objects.create(
                curriculum=self.curriculum,
                position=position,
                slug=f"skill-{position}",
                title=title,
                summary=f"Learn how to {title.lower()} in a working project.",
            )
        self.campaign = RegistrationCampaign.objects.create(
            slug="practical-course",
            title=self.family.title,
            current_course=self.cohort,
        )
        self.url = reverse("course_family", args=[self.family.slug])

    def add_submission(self, cohort=None, *, volunteer=False):
        cohort = cohort or self.cohort
        user = User.objects.create_user(username=f"learner-{cohort.pk}")
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        return ProjectSubmission.objects.create(
            project=cohort.project_set.first(),
            student=user,
            enrollment=enrollment,
            github_link="https://github.com/example/learner-project",
            volunteer_review_only=volunteer,
        )

    def test_weekly_offer_allows_a_closed_campaign_while_the_cohort_is_running(self):
        from core.models import NewsletterOffer

        self.family.newsletter_offer = NewsletterOffer.objects.create(
            slug="weekly",
            heading="Get the Weekly",
            body="A weekly email.",
            submit_label="Subscribe",
        )
        self.family.save(update_fields=["newsletter_offer"])
        self.assertNotContains(self.client.get(self.url), "data-newsletter-placement")

        self.cohort.registration_url = f"https://courses.example.org/register/{self.campaign.slug}"
        self.cohort.save(update_fields=["registration_url"])
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])

        response = self.client.get(self.url)
        self.assertContains(response, 'data-newsletter-placement="in-text"')
        self.assertContains(response, 'data-newsletter-placement="mid-page"')
        self.assertContains(response, "Registration is closed.")
        self.assertNotContains(response, "You can still join.")
        self.assertContains(response, 'name="intent" value="notify"')

    def test_registration_opens_the_page_and_real_evidence_closes_it(self):
        self.add_submission()

        response = self.client.get(self.url)
        body = response.content.decode()

        self.assertContains(response, self.family.prerequisites)
        self.assertContains(response, self.family.outcome)
        # The registration page's order (design review D3): the program, who
        # it is for, what you build, what people built, and how to take it
        # (the two option cards) last.
        self.assertLess(body.index('id="course-program"'), body.index('id="audience-heading"'))
        self.assertLess(
            body.index('id="audience-heading"'),
            body.index('id="transformation-heading"'),
        )
        self.assertLess(
            body.index('id="transformation-heading"'),
            body.index("Explore all learner projects"),
        )
        self.assertLess(
            body.index("Explore all learner projects"),
            body.index('id="register-heading"'),
        )
        self.assertContains(response, 'class="family-join has-two"')
        self.assertContains(response, 'class="family-option-list"', count=2)
        self.assertContains(
            response,
            f"{reverse('all_projects')}?course={self.family.slug}",
        )
        self.assertContains(response, reverse("registration_campaign", args=[self.campaign.slug]))
        self.assertNotContains(response, 'id="editions-heading"')
        self.assertNotContains(response, "What people build")
        self.assertNotContains(response, 'class="family-built-grid"')

    def test_transformation_uses_three_repository_authored_scenes(self):
        response = self.client.get(self.url)

        transformation = response.context["family_transformation"]
        self.assertEqual(transformation, self.family.progression)
        # The journey uses the shared three-stage cards include
        # (core/_stage_cards.html -> core/_stage_card.html), with only the
        # 3-card grid breaking out to the wider landing shell width while the
        # rest of the course page stays in the normal content column.
        self.assertContains(
            response, '<div class="card-grid card-grid-3 stage-cards shell-breakout">', count=1
        )
        self.assertContains(response, '<article class="card stage-card">', count=3)
        self.assertNotContains(response, 'class="card stage-list"')
        # Progressive numbered circle badges (1, 2, 3).
        section = self.journey_section(response)
        self.assertIn('<span class="step-number" aria-hidden="true">1</span>', section)
        self.assertIn(
            '<span class="step-number step-number-2" aria-hidden="true">2</span>', section
        )
        self.assertIn(
            '<span class="step-number step-number-3" aria-hidden="true">3</span>', section
        )
        for step in self.family.progression:
            self.assertContains(response, step["heading"])
            self.assertContains(response, step["description"])
        self.assertNotIn("Attempt 1", section)
        self.assertContains(response, 'class="family-chapter family-transformation"', count=1)

    def journey_section(self, response) -> str:
        """The rendered three-stage section, markup only."""

        body = response.content.decode()
        start = body.index('class="family-chapter family-transformation"')
        return body[start : body.index("</section>", start)]

    def hero_section(self, response) -> str:
        """The rendered hero, markup only (up to the illustration)."""

        body = response.content.decode()
        start = body.index('class="registration-hero-body')
        end = body.index('class="course-hero-art"', start)
        return body[start:end]

    def test_transformation_uses_neutral_start_and_shared_pipeline_art(self):
        self.family.slug = "de-zoomcamp"
        self.family.save(update_fields=["slug"])

        response = self.client.get(reverse("course_family", args=[self.family.slug]))
        section = self.journey_section(response)

        self.assertContains(response, "course-journey-start-768w.")
        self.assertContains(response, "course-journey-start-dark-768w.")
        # The family's own scene is the hero's, drawn once: stage 2 used to
        # repeat it a few hundred pixels below, which read as a template
        # accident rather than a story.
        self.assertContains(
            response, 'src="/static/core/illustrations/delivery/course-de-zoomcamp-768w.', count=1
        )
        self.assertNotIn("course-de-zoomcamp-", section)
        self.assertIn("home-step-2-768w.", section)
        self.assertIn("home-step-3-768w.", section)
        self.assertContains(response, 'class="course-hero-art"')

    def test_journey_cards_carry_no_proof_block(self):
        # Owner feedback (2026-09): the dashed-divider "proof" block that
        # used to close each card was too busy and mostly redundant with
        # sections the page already draws further down (syllabus, built);
        # the cards now end on their own description, the same clean shape
        # as the home page's climb cards.
        self.add_submission()

        response = self.client.get(self.url)
        section = self.journey_section(response)

        self.assertNotIn('class="journey-proof"', section)
        self.assertNotIn("Prerequisites", section)
        self.assertNotIn(self.family.prerequisites, section)
        self.assertNotIn('href="#syllabus-heading"', section)
        self.assertNotIn("Peer-reviewed", section)
        self.assertNotIn('href="#built-heading"', section)
        # Every stage ends on its own <p> description; nothing follows it
        # (the closing </article> is the shared stage template's own).
        self.assertEqual(section.count("</p>\n</article>"), 3)

    def test_prerequisites_answer_who_it_is_for_and_the_hero_has_no_facts_strip(self):
        self.family.weekly_commitment = "10–15 hours a week"
        self.family.save(update_fields=["weekly_commitment"])

        response = self.client.get(self.url)
        body = response.content.decode()

        audience = body[
            body.index('id="audience-heading"') : body.index(
                "</section>", body.index('id="audience-heading"')
            )
        ]
        self.assertIn("Prerequisites", audience)
        self.assertIn(self.family.prerequisites, audience)
        self.assertIn(self.family.starting_point, audience)
        # Owner (2026-12): the facts strip under the hero is gone entirely --
        # no cost / format / syllabus / time cells anywhere on the page.
        self.assertNotIn("family-facts", body)
        self.assertNotIn('aria-label="Course facts"', body)
        self.assertNotIn(self.family.weekly_commitment, body)
        self.assertNotIn("Prerequisites", self.journey_section(response))

    def test_unpublished_retired_and_other_course_skills_are_not_promoted(self):
        modules = list(self.curriculum.modules.order_by("position"))
        modules[0].published = False
        modules[0].save(update_fields=["published"])
        modules[1].retired_at = timezone.now()
        modules[1].save(update_fields=["retired_at"])
        other = Course.objects.create(slug="other", title="Other")
        other_curriculum = SharedCurriculum.objects.create(course=other)
        SharedModule.objects.create(
            curriculum=other_curriculum, position=0, slug="other-skill", title="Other skill"
        )

        response = self.client.get(self.url)

        self.assertNotContains(response, "Prepare the data")
        self.assertNotContains(response, "Train a model")
        self.assertNotContains(response, "Other skill")
        self.assertContains(response, "Evaluate predictions")

    def test_learner_proof_requires_a_real_public_nonvolunteer_submission(self):
        self.add_submission(volunteer=True)
        hidden = make_cohort(self.family, 2027, visible=False, project_count=1)
        self.add_submission(hidden)
        other = Course.objects.create(slug="other", title="Other")
        self.add_submission(make_cohort(other, 2026, project_count=1))

        response = self.client.get(self.url)

        self.assertNotContains(response, "Explore learner projects")
        self.assertNotContains(response, "Put it into practice")

    def test_the_project_row_links_to_its_project_page(self):
        # The separate Projects block is gone: the project is a row of the
        # one program list, its title linking to the project page without
        # redundant "Read the project brief" links.
        self.project.instructions_url = "https://github.com/example/course/blob/main/project.md"
        self.project.save(update_fields=["instructions_url"])

        response = self.client.get(self.url)

        self.assertNotContains(response, 'id="project-heading"')
        self.assertNotContains(response, "Read the project brief")
        self.assertNotContains(response, self.project.instructions_url)
        self.assertContains(
            response,
            reverse(
                "cohort_project",
                kwargs={
                    "course_slug": self.family.slug,
                    "cohort_identifier": self.cohort.identifier,
                    "project_slug": self.project.slug,
                },
            ),
        )
        self.assertNotContains(response, "Explore learner projects")

    def test_empty_family_omits_unsupported_narrative_and_proof(self):
        family = Course.objects.create(slug="empty", title="Empty course")
        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertEqual(response.status_code, 200)
        for marker in (
            "Starting point",
            'id="register-heading"',
            'id="certificate-heading"',
            'id="stories-heading"',
            'id="transformation-heading"',
        ):
            with self.subTest(marker=marker):
                self.assertNotContains(response, marker)

    def test_authored_prerequisites_and_outcome_are_escaped(self):
        self.family.prerequisites = "<script>before()</script>"
        self.family.outcome = "<script>after()</script>"
        self.family.save(update_fields=["prerequisites", "outcome"])
        response = self.client.get(self.url)

        self.assertContains(response, "&lt;script&gt;before()&lt;/script&gt;")
        self.assertContains(response, "&lt;script&gt;after()&lt;/script&gt;")
        self.assertNotContains(response, "<script>before()")

    def test_course_description_preserves_learning_notes_and_escapes_markup(self):
        self.family.description = (
            "A practical course.\n\nThis course is educational; results are not guaranteed."
            "\n\n<script>unsafe()</script>"
        )
        self.family.save(update_fields=["description"])
        response = self.client.get(self.url)
        body = response.content.decode()

        # Owner feedback (2026-09): the learning notes used to sit behind a
        # collapsible mid-page, then briefly under the hero lede (too much
        # text stacked in the cream hero band above the CTAs); they now
        # render as plain prose of their own in the body, still not a
        # disclosure, and not inside the hero any more.
        self.assertNotContains(response, '<details class="family-overview"')
        self.assertNotContains(response, "About this course and learning notes")
        self.assertContains(response, "This course is educational; results are not guaranteed.")
        self.assertNotContains(response, "<script>unsafe()")
        self.assertNotIn("This course is educational", self.hero_section(response))
        # The overview is the page's intro: the first section under the hero.
        intro = body[
            body.index('id="registration-about-heading"') : body.index(
                "</section>", body.index('id="registration-about-heading"')
            )
        ]
        self.assertIn("This course is educational", intro)

    def test_whitespace_prerequisites_do_not_leave_an_empty_label(self):
        self.family.prerequisites = " \n "
        self.family.starting_point = " \n "
        self.family.save(update_fields=["prerequisites", "starting_point"])
        response = self.client.get(self.url)

        self.assertNotContains(response, 'id="starting-point-heading"')
        self.assertNotContains(response, 'id="fit-heading"')
        self.assertNotContains(response, "Prerequisites")

    def test_repository_prerequisites_and_starting_point_render_in_separate_sections(self):
        response = self.client.get(self.url)
        body = response.content.decode()

        self.assertContains(response, self.family.prerequisites)
        starting_point_section = body.split('class="card family-starting-point"', 1)[1].split(
            "</article>", 1
        )[0]
        self.assertIn(self.family.starting_point, starting_point_section)
        self.assertNotIn(self.family.prerequisites, starting_point_section)

    def test_whitespace_weekly_commitment_does_not_leave_an_empty_line(self):
        self.family.weekly_commitment = " \n "
        self.family.save(update_fields=["weekly_commitment"])

        response = self.client.get(self.url)

        self.assertNotContains(response, 'id="commitment-heading"')
        self.assertNotContains(response, "Time and cost")

    def test_self_paced_route_omits_cohort_certificate_promise(self):
        self.cohort.delivery_mode = DeliveryMode.SELF_PACED
        self.cohort.save(update_fields=["delivery_mode"])
        self.campaign.delete()
        response = self.client.get(self.url)

        # No live cohort planned: the state's one action (courses/course_state.py).
        self.assertContains(response, ">Start self-paced</a>")
        self.assertNotContains(response, 'id="certificate-heading"')

    def test_current_live_cohort_has_conditional_certificate_explanation(self):
        response = self.client.get(self.url)

        self.assertContains(response, 'id="certificate-heading"')
        self.assertContains(response, "To earn it, pass a project in the 2026 cohort.")
        self.assertContains(response, "Projects are graded by peer review.")
        self.assertNotContains(response, "does not earn a certificate")
        self.assertNotContains(response, "Certificate eligibility depends on")

    def test_certificate_names_the_cohort_project_requirement(self):
        self.cohort.min_projects_to_pass = 2
        self.cohort.save(update_fields=["min_projects_to_pass"])

        response = self.client.get(self.url)

        self.assertContains(response, "To earn it, pass 2 projects in the 2026 cohort.")

    def test_finished_cohort_does_not_promise_a_new_certificate(self):
        self.cohort.finished = True
        self.cohort.save(update_fields=["finished"])
        response = self.client.get(self.url)

        self.assertNotContains(response, 'id="certificate-heading"')

    def test_materials_only_shared_curriculum_family_links_to_the_platform(self):
        # This family's setUp already imported a SharedCurriculum, so once its
        # only campaign is gone the materials card should keep the visitor on
        # the platform (the first published module) instead of sending them
        # to the source repository -- even though ``github_repo_url`` is set.
        self.campaign.delete()
        response = self.client.get(self.url)

        # The owner's flow: register first (enrolling in the cohort, behind
        # the learner-profile gate), with module 1 one secondary click away.
        enrollment_url = reverse(
            "cohort_enrollment", args=[self.family.slug, self.cohort.identifier]
        )
        # The cohort is running: the reader joins it (courses/course_state.py).
        self.assertContains(response, f"Join the {self.cohort.identifier} cohort", count=1)
        self.assertContains(response, f'href="{enrollment_url}"', count=1)
        self.assertContains(response, "Browse the program")
        self.assertNotContains(response, "Open the course on GitHub")
        self.assertNotContains(response, "Register interest")
        self.assertNotContains(response, "Self-paced · start now")

    def test_shared_syllabus_renders_source_summary_beneath_linked_title(self):
        module = self.curriculum.modules.order_by("position").first()
        assert module is not None

        response = self.client.get(self.url)

        self.assertContains(response, module.summary)
        self.assertContains(response, module.title)

    def test_materials_only_legacy_family_has_an_honest_github_action(self):
        # A family with no imported SharedCurriculum has no module pages to
        # send a visitor to, so the repository stays the only real materials
        # destination.
        family = Course.objects.create(
            slug="legacy-course",
            title="Legacy Course",
            github_repo_url="https://github.com/example/legacy-course",
        )
        make_cohort(family, 2025)

        response = self.client.get(reverse("course_family", args=[family.slug]))

        # Its only cohort is over and none is announced: start self-paced,
        # which for this family is the repository.
        self.assertContains(response, ">Start self-paced</a>")
        self.assertContains(response, 'href="https://github.com/example/legacy-course"')
        self.assertNotContains(response, "Register interest")
        self.assertNotContains(response, "Self-paced · start now")

    def test_legacy_homework_syllabus_shows_overview_without_cohort_lms_links(self):
        family = Course.objects.create(
            slug="legacy-syllabus",
            title="Legacy Syllabus",
            github_repo_url="https://github.com/example/legacy-syllabus",
        )
        cohort = make_cohort(family, 2025)
        homework = Homework.objects.create(
            course=cohort,
            slug="first-homework",
            title="Homework 1: Inspect the data",
            description="Explore and validate the source dataset.",
            due_date=timezone.now(),
        )

        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertContains(response, "Inspect the data")
        self.assertContains(response, homework.description)
        # Public landing syllabus is an overview without cohort LMS links or deadlines.
        self.assertNotContains(
            response,
            reverse(
                "cohort_homework",
                args=[family.slug, cohort.identifier, homework.slug],
            ),
        )

    def test_signed_in_enrolled_learner_sees_continue_cta_and_cohort_editions(self):
        user = User.objects.create_user(username="enrolled-landing-learner")
        Enrollment.objects.create(student=user, course=self.cohort)
        self.client.force_login(user)

        response = self.client.get(self.url)

        cohort_url = reverse("cohort", args=[self.family.slug, self.cohort.identifier])
        self.assertContains(response, f"Continue in the {self.cohort.identifier} cohort")
        self.assertContains(response, f'href="{cohort_url}"')
        # Its cohort is running, not past: no "Previous cohorts" row yet.
        self.assertNotContains(response, 'id="editions-heading"')

    def test_catalog_tools_are_named_under_the_program_heading(self):
        # Design review A8: five chips alone under a band head was the weakest
        # chapter; the tools are the program's subline instead.
        self.family.catalog_tools = ["Docker", "dbt", "Spark"]
        self.family.save(update_fields=["catalog_tools"])

        response = self.client.get(self.url)

        self.assertNotContains(response, 'id="tools-heading"')
        program = response.content.decode().split('id="course-program"', 1)[1]
        subline = program[program.index("<p>") : program.index("</p>")]
        self.assertTrue(subline.endswith("Docker, dbt, Spark"), subline)

    def test_past_cohort_end_date_does_not_promise_a_new_certificate(self):
        self.cohort.end_date = timezone.localdate() - timedelta(days=1)
        self.cohort.save(update_fields=["end_date"])
        response = self.client.get(self.url)

        self.assertNotContains(response, 'id="certificate-heading"')

    def test_starting_point_is_editable_through_the_family_admin(self):
        family_admin = admin.site._registry[Course]
        assert family_admin.fields is not None
        self.assertIn("starting_point", family_admin.fields)
        self.assertIn("prerequisites", family_admin.fields)


class ApplicationCourseHeroTests(TestCase):
    """The approval-gated family hero, without the slop (owner, 2026-12-11)."""

    def setUp(self):
        self.family = Course.objects.create(
            slug="application-course",
            title="Application Course",
            github_repo_url="https://github.com/example/application-course",
        )
        today = timezone.localdate()
        self.cohort = make_cohort(self.family, 2026, start_date=today - timedelta(days=30))
        self.cohort.end_date = today + timedelta(days=30)
        self.cohort.curriculum_format = "shared"
        self.cohort.requires_registration_approval = True
        self.cohort.save(
            update_fields=["end_date", "curriculum_format", "requires_registration_approval"]
        )
        curriculum = SharedCurriculum.objects.create(course=self.family)
        SharedModule.objects.create(
            curriculum=curriculum, position=0, slug="intro", title="Intro", summary="Start."
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="application-course",
            title=self.family.title,
            edition_label="2026 cohort",
            current_course=self.cohort,
            requires_approval=True,
            registration_baseline_cohort=self.cohort,
            registration_baseline_count=1840,
        )
        self.url = reverse("course_family", args=[self.family.slug])

    def hero(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="registration-hero-body')
        return body[start : body.index('class="course-hero-art"', start)]

    @staticmethod
    def said(fragment: str) -> str:
        """The words a fragment renders, without its markup."""

        return " ".join(re.sub(r"<[^>]+>", " ", fragment).split())

    def self_paced_card(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="card family-materials-card"')
        return body[start : body.index("</article>", start)]

    def test_the_visitor_hero_is_one_line_and_apply_alone(self):
        hero = self.hero(self.client.get(self.url))
        line = re.search(r'<p class="course-hero-state">(.*?)</p>', hero, re.S)

        assert line is not None
        # One line says it all: the count leads it and is not said a second time.
        self.assertTrue(
            self.said(line.group(0)).startswith(
                f"1,840 registered · ends on {schedule_date(self.cohort.end_date)} · "
            ),
            self.said(line.group(0)),
        )
        self.assertNotIn('class="registration-count"', hero)
        self.assertNotIn('<span class="chip">', hero)
        self.assertNotIn("already registered", hero)
        self.assertNotIn("Running now", hero)
        # Each fact keeps its separator, so a phone wraps the line between facts.
        facts = re.findall(r'<span class="course-hero-fact">(.*?)</span>', line.group(1))
        self.assertEqual(facts[0], "1,840 registered ·")
        self.assertEqual(facts[-1], "free")
        self.assertEqual(self.said(line.group(0)), " ".join(facts))
        self.assertEqual(hero.count('class="cta cta-primary'), 1)
        self.assertIn(">Apply for this course</a>", hero)
        self.assertNotIn("cta-secondary", hero)

    def test_a_reader_without_a_registration_is_never_offered_module_1(self):
        user = User.objects.create_user(username="visitor", email="visitor@example.com")
        for viewer in (None, user):
            with self.subTest(signed_in=viewer is not None):
                if viewer is not None:
                    self.client.force_login(viewer)
                response = self.client.get(self.url)

                self.assertNotContains(response, "Start module 1")
                # Their self-paced card sends them to the program the page carries.
                self.assertIn(
                    'href="#course-program">Browse the program</a>', self.self_paced_card(response)
                )
                self.assertContains(response, 'id="course-program"')

    def test_module_1_is_the_way_in_for_a_registration_that_stands(self):
        user = User.objects.create_user(username="applicant", email="applicant@example.com")
        self.client.force_login(user)
        module_url = reverse("shared_module", args=[self.family.slug, "intro"])
        start = f'href="{module_url}">Start module 1</a>'
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            email=user.email,
            user=user,
            name="Applicant",
            country="DE",
            region="Europe",
        )
        for status, sentence in (
            (
                CourseRegistration.Status.PENDING,
                "Your application for the 2026 cohort is under review",
            ),
            (
                CourseRegistration.Status.APPROVED,
                "Application accepted for the 2026 cohort. Not enrolled yet.",
            ),
            (
                CourseRegistration.Status.REJECTED,
                "Your application for the 2026 cohort was not accepted",
            ),
        ):
            with self.subTest(status=status):
                registration.status = status
                registration.save(update_fields=["status"])
                response = self.client.get(self.url)
                hero = self.hero(response)

                # One status sentence, repeated in no pill, and no way back to Apply.
                self.assertIn(f'<p class="family-action-status" role="status">{sentence}</p>', hero)
                self.assertNotIn("status-pill", hero)
                self.assertNotIn("Apply for this course", hero)
                if status == CourseRegistration.Status.REJECTED:
                    self.assertNotContains(response, "Start module 1")
                    self.assertNotIn("cta-primary", hero)
                    self.assertIn(
                        'href="#course-program">Browse the program</a>',
                        self.self_paced_card(response),
                    )
                else:
                    # The primary action of the hero; the self-paced card's way in too.
                    self.assertIn(start, hero)
                    self.assertEqual(hero.count('class="cta cta-primary'), 1)
                    self.assertNotIn("cta-secondary", hero)
                    self.assertIn(start, self.self_paced_card(response))

    def test_an_enrolled_learner_continues_and_opens_module_1_from_the_self_paced_card(self):
        user = User.objects.create_user(username="learner", email="learner@example.com")
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            email=user.email,
            user=user,
            name="Learner",
            country="DE",
            region="Europe",
            status=CourseRegistration.Status.APPROVED,
        )
        Enrollment.objects.create(student=user, course=self.cohort)
        self.client.force_login(user)

        response = self.client.get(self.url)

        self.assertIn("Continue in the 2026 cohort", self.hero(response))
        module_url = reverse("shared_module", args=[self.family.slug, "intro"])
        self.assertIn(f'href="{module_url}">Start module 1</a>', self.self_paced_card(response))


class CourseFamilyOutcomeStatsTests(TestCase):
    """The honest, live-computed outcome-numbers strip (courses.course_page_content
    .family_outcome_stats): real counts across every visible cohort of the family,
    with the whole strip omitted when nobody is enrolled and the certificate stat
    alone omitted when that count is zero rather than shown as a misleading "0".
    """

    def setUp(self):
        self.family = Course.objects.create(slug="stats-course", title="Stats Course")
        self.cohort = make_cohort(self.family, 2021, project_count=1)
        self.url = reverse("course_family", args=[self.family.slug])
        self._enrollment_count = 0

    def enroll(self, *, cohort=None, certificate_url=""):
        cohort = cohort or self.cohort
        self._enrollment_count += 1
        user = User.objects.create_user(username=f"stats-learner-{self._enrollment_count}")
        return Enrollment.objects.create(
            student=user, course=cohort, certificate_url=certificate_url
        )

    def submit(self, enrollment):
        return ProjectSubmission.objects.create(
            project=enrollment.course.project_set.first(),
            student=enrollment.student,
            enrollment=enrollment,
            github_link=f"https://github.com/example/repo-{enrollment.pk}",
        )

    def test_strip_shows_live_signup_certificate_and_submission_counts(self):
        self.enroll()
        graduate_one = self.enroll(certificate_url="https://example.com/certificate-1.pdf")
        graduate_two = self.enroll(certificate_url="https://example.com/certificate-2.pdf")
        self.submit(graduate_one)
        self.submit(graduate_two)

        response = self.client.get(self.url)

        stats = {stat.label: stat.value for stat in response.context["family_outcome_stats"]}
        self.assertEqual(stats["cohort since 2021"], "1")
        self.assertEqual(stats["sign ups"], "3")
        self.assertEqual(stats["graduates"], "2")
        self.assertEqual(stats["projects"], "2")
        labels = [stat.label for stat in response.context["family_outcome_stats"]]
        self.assertEqual(labels, ["cohort since 2021", "sign ups", "projects", "graduates"])
        self.assertContains(response, 'id="outcomes-heading"')
        self.assertContains(response, "cohort since 2021")
        self.assertContains(response, "sign ups")
        self.assertContains(response, "graduates")
        self.assertContains(response, "projects")
        self.assertNotContains(response, "enrolled since 2021")

    def test_published_campaign_count_leads_with_registrations_not_enrollments(self):
        self.enroll()
        RegistrationCampaign.objects.create(
            slug="stats-course",
            title=self.family.title,
            current_course=self.cohort,
            registration_baseline_cohort=self.cohort,
            registration_baseline_count=47,
        )

        response = self.client.get(self.url)

        stats = response.context["family_outcome_stats"]
        # The cohorts count leads the strip; the published registration total
        # follows it, still ahead of every other stat.
        self.assertEqual((stats[0].value, stats[0].label), ("1", "cohort since 2021"))
        self.assertEqual((stats[1].value, stats[1].label), ("47", "registrations"))
        self.assertNotContains(response, "enrolled since 2021")
        # Not the rendered tile text -- a page-local CSS comment names every
        # possible stat label generically, so the check is scoped to the
        # actual <span> the tile renders rather than a bare substring.
        self.assertNotContains(response, "<span>sign ups</span>")

    def test_published_single_registration_uses_singular_label(self):
        RegistrationCampaign.objects.create(
            slug="stats-course",
            title=self.family.title,
            current_course=self.cohort,
            registration_baseline_cohort=self.cohort,
            registration_baseline_count=1,
        )

        response = self.client.get(self.url)

        stats = response.context["family_outcome_stats"]
        self.assertEqual((stats[1].value, stats[1].label), ("1", "registration"))

    def test_closed_family_campaign_uses_attributable_historical_registrations(self):
        self.enroll()
        self.cohort.registration_url = "https://courses.datatalks.club/register/stats-course/"
        self.cohort.save(update_fields=["registration_url"])
        campaign = RegistrationCampaign.objects.create(
            slug="stats-course",
            title=self.family.title,
            current_course=None,
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort,
            email="historical@example.com",
        )

        response = self.client.get(self.url)

        stats = response.context["family_outcome_stats"]
        self.assertEqual((stats[1].value, stats[1].label), ("1", "registration"))
        self.assertNotContains(response, "enrolled since 2021")
        # Not the rendered tile text -- a page-local CSS comment names every
        # possible stat label generically, so the check is scoped to the
        # actual <span> the tile renders rather than a bare substring.
        self.assertNotContains(response, "<span>sign ups</span>")

    def test_a_family_with_nobody_enrolled_omits_the_whole_strip(self):
        empty_family = Course.objects.create(slug="no-one-yet", title="No One Yet")
        make_cohort(empty_family, 2026)

        response = self.client.get(reverse("course_family", args=[empty_family.slug]))

        self.assertEqual(response.context["family_outcome_stats"], ())
        self.assertNotContains(response, 'class="family-outcomes"')
        self.assertNotContains(response, 'id="outcomes-heading"')

    def test_a_family_with_no_certificates_omits_only_that_one_stat(self):
        self.enroll()
        submitter_one = self.enroll()
        submitter_two = self.enroll()
        self.submit(submitter_one)
        self.submit(submitter_two)

        response = self.client.get(self.url)

        labels = [stat.label for stat in response.context["family_outcome_stats"]]
        self.assertEqual(labels, ["cohort since 2021", "sign ups", "projects"])
        self.assertNotContains(response, "graduates")
        self.assertContains(response, "sign ups")

    def test_hidden_cohorts_are_not_counted(self):
        self.enroll()
        hidden = make_cohort(self.family, 2027, visible=False)
        self.enroll(cohort=hidden, certificate_url="https://example.com/certificate.pdf")

        response = self.client.get(self.url)

        stats = {stat.label: stat.value for stat in response.context["family_outcome_stats"]}
        self.assertEqual(stats["cohort since 2021"], "1")
        self.assertEqual(stats["sign ups"], "1")
        self.assertNotIn("graduates", stats)


class CourseFamilySyllabusMergeTests(TestCase):
    """One "Program and schedule" list: modules, projects and milestones together.

    The separate Dates, Program and Projects blocks are one ordered list: a
    row per module with its homework deadline, each project at its
    chronological slot with its attempts' submit and peer-review dates, and
    the course start and end.
    """

    def syllabus_section(self, response) -> str:
        body = response.content.decode()
        start = body.index('id="course-program"')
        return body[start : body.index("</section>", start)]

    def test_a_midterm_lands_between_the_homeworks_it_falls_between(self):
        family = Course.objects.create(slug="ml-zoomcamp-like", title="ML-Zoomcamp-Like")
        cohort = make_cohort(family, 2026, homework_count=4)
        RegistrationCampaign.objects.create(
            slug="ml-zoomcamp-like", title=family.title, current_course=cohort
        )
        homeworks = list(cohort.homework_set.order_by("due_date"))
        midterm_due = homeworks[1].due_date + timedelta(hours=12)
        midterm = cohort.project_set.create(
            slug="midterm",
            title="Midterm project",
            submission_due_date=midterm_due,
            peer_review_due_date=midterm_due + timedelta(days=7),
        )
        capstone_due = homeworks[-1].due_date + timedelta(days=14)
        capstone = cohort.project_set.create(
            slug="capstone",
            title="Capstone project",
            submission_due_date=capstone_due,
            peer_review_due_date=capstone_due + timedelta(days=7),
        )

        response = self.client.get(reverse("course_family", args=[family.slug]))
        section = self.syllabus_section(response)

        # One list, uniform rows -- no separate Dates or Projects block.
        self.assertNotContains(response, "Project submissions")
        self.assertNotContains(response, 'id="course-dates"')
        self.assertNotContains(response, 'id="project-heading"')
        self.assertNotContains(response, "family_projects")
        rows = response.context["family_marketing"].sections[0].rows
        self.assertEqual(
            [(row.kind, row.title) for row in rows],
            [
                ("milestone", "Course starts"),
                ("module", "Homework 1"),
                ("module", "Homework 2"),
                ("project", "Midterm project"),
                ("module", "Homework 3"),
                ("module", "Homework 4"),
                ("project", "Capstone project"),
            ],
        )
        # Each title once: a single-attempt project does not repeat its name.
        for title in ("Midterm project", "Capstone project", "Homework 2", "Course starts"):
            self.assertEqual(section.count(title), 1, title)
        for project, slug in zip(
            [row for row in rows if row.kind == "project"],
            (midterm.slug, capstone.slug),
            strict=True,
        ):
            self.assertEqual(len(project.attempts), 1)
            self.assertEqual(project.attempts[0].title, "")
            self.assertEqual(
                [chip.label for chip in project.attempts[0].dates], ["Submit", "Peer review"]
            )
            self.assertIn(
                reverse(
                    "cohort_project",
                    kwargs={
                        "course_slug": family.slug,
                        "cohort_identifier": cohort.identifier,
                        "project_slug": slug,
                    },
                ),
                section,
            )
        self.assertNotIn("<span>Peer review</span>", section)
        self.assertNotIn("steps-attempt", section)
        self.assertNotIn("◆", section)
        self.assertNotIn("submit by", section)


class CourseFamilyProgramScheduleTests(TestCase):
    """A running cohort's modules take their placements' homework deadlines."""

    def setUp(self):
        today = timezone.localdate()
        self.family = Course.objects.create(slug="schedule-course", title="Schedule Course")
        self.cohort = make_cohort(self.family, today.year, start_date=today - timedelta(days=20))
        self.cohort.end_date = today + timedelta(days=60)
        self.cohort.save(update_fields=["end_date"])
        curriculum = SharedCurriculum.objects.create(course=self.family)
        now = timezone.now()
        for position, (title, days) in enumerate((("Ingest data", -5), ("Model it", 5))):
            module = SharedModule.objects.create(
                curriculum=curriculum,
                position=position,
                slug=f"m{position + 1}",
                title=title,
                summary=f"Learn to {title.lower()}.",
            )
            homework = Homework.objects.create(
                course=self.cohort,
                slug=f"hw{position + 1}",
                title=f"Homework {position + 1}: {title}",
                due_date=now + timedelta(days=days),
            )
            CohortSharedModule.objects.create(
                cohort=self.cohort,
                shared_module=module,
                position=position,
                terminal_homework=homework,
            )
        Homework.objects.create(
            course=self.cohort,
            slug="bonus",
            title="Bonus workshop",
            due_date=now + timedelta(days=10),
        )
        self.url = reverse("course_family", args=[self.family.slug])

    def section(self, response) -> str:
        body = response.content.decode()
        start = body.index('id="course-program"')
        return body[start : body.index("</section>", start)]

    def test_one_merged_section_with_exactly_one_next_deadline(self):
        response = self.client.get(self.url)
        section = self.section(response)

        self.assertIn(">Program and schedule</h2>", section)
        self.assertNotContains(response, 'id="course-dates"')
        self.assertNotContains(response, 'id="project-heading"')
        self.assertEqual(section.count("Next deadline"), 1)
        rows = response.context["family_marketing"].sections[0].rows
        self.assertEqual(
            [(row.kind, row.title, row.number, row.is_next) for row in rows],
            [
                ("milestone", "Course starts", "", False),
                ("module", "Ingest data", "1", False),
                ("module", "Model it", "2", True),
                ("homework", "Bonus workshop", "", False),
                ("milestone", "Course ends", "", False),
            ],
        )
        # Joined by placement, never by title, and never "Homework N" or
        # noisy "Homework due" / "Project" eyebrows above dates.
        self.assertNotIn("Homework 1", section)
        self.assertNotIn("Homework 2", section)
        self.assertNotIn("Homework due", section)
        self.assertNotIn("◆", section)
        self.assertIn(reverse("shared_module", args=[self.family.slug, "m2"]), section)
        for title in ("Ingest data", "Model it", "Bonus workshop"):
            self.assertEqual(section.count(title), 1, title)

    def test_the_states_are_decided_for_today_on_the_server(self):
        response = self.client.get(self.url)

        self.assertEqual(response.context["today"], timezone.localdate())
        section = self.section(response)
        self.assertIn('class="steps-item steps-module is-next"', section)
        self.assertEqual(section.count('class="steps-item steps-milestone is-past"'), 1)
        self.assertEqual(section.count('class="steps-item steps-module is-past"'), 1)
        self.assertEqual(section.count('class="steps-when is-past"'), 2)
        self.assertNotIn("✓", section)


class CourseFamilyPlannedDeadlineTests(TestCase):
    """An upcoming cohort whose homework is not written yet (owner t4431u).

    DE Zoomcamp 2027 placed its six modules with no homework, and the
    timeline showed no date beside any module.  The placement's planned
    deadline (cohort.yaml ``due_at``) is each module's deadline, with its
    countdown, and "Next deadline" marks module 1, never "Course starts".
    """

    def setUp(self):
        today = timezone.localdate()
        self.family = Course.objects.create(slug="planned-course", title="Planned Course")
        self.cohort = make_cohort(
            self.family, today.year + 1, start_date=today + timedelta(days=30)
        )
        self.cohort.end_date = today + timedelta(days=120)
        self.cohort.save(update_fields=["end_date"])
        curriculum = SharedCurriculum.objects.create(course=self.family)
        start = timezone.now() + timedelta(days=30)
        self.dues = []
        for position, title in enumerate(("Ingestion", "Orchestration", "Warehouses")):
            module = SharedModule.objects.create(
                curriculum=curriculum,
                position=position,
                slug=f"0{position + 1}-module",
                title=title,
                summary=f"Learn {title.lower()}.",
            )
            due = (start + timedelta(days=7 * (position + 1))).replace(microsecond=0)
            self.dues.append(due)
            CohortSharedModule.objects.create(
                cohort=self.cohort,
                shared_module=module,
                position=position,
                homework_due_at=due,
            )
        self.url = reverse("course_family", args=[self.family.slug])

    def test_every_module_shows_its_planned_deadline_and_countdown(self):
        response = self.client.get(self.url)
        body = response.content.decode()
        start = body.index('id="course-program"')
        section = body[start : body.index("</section>", start)]

        rows = response.context["family_marketing"].sections[0].rows
        modules = [row for row in rows if row.kind == "module"]
        self.assertEqual(len(modules), 3)
        for row, due in zip(modules, self.dues, strict=True):
            self.assertIsNotNone(row.when, row.title)
            self.assertEqual(row.when.timestamp_iso, due.isoformat())
            self.assertEqual(row.when.deadline_iso, due.isoformat())
            self.assertIn(f'data-deadline="{due.isoformat()}"', section)
        self.assertEqual(
            [(row.kind, row.title) for row in rows if row.is_next],
            [("module", "Ingestion")],
        )
        self.assertEqual(section.count("Next deadline"), 1)
        self.assertIn('class="steps-item steps-milestone"', section)
        self.assertNotIn('class="steps-item steps-milestone is-next"', section)

    def test_a_bound_homework_deadline_wins_over_the_plan(self):
        placement = CohortSharedModule.objects.get(cohort=self.cohort, position=0)
        homework_due = self.dues[0] + timedelta(days=2)
        placement.terminal_homework = Homework.objects.create(
            course=self.cohort, slug="hw1", title="Homework 1", due_date=homework_due
        )
        placement.save(update_fields=["terminal_homework"])

        response = self.client.get(self.url)

        first = next(
            row
            for row in response.context["family_marketing"].sections[0].rows
            if row.kind == "module"
        )
        self.assertEqual(first.when.timestamp_iso, homework_due.isoformat())


class CourseFamilyProjectGalleryTests(TestCase):
    """The inline learner-work gallery: a handful of real project-submission cards
    (courses.views.project_gallery_groups.family_project_submissions), reusing the
    same fields the family/site project galleries already show -- submitter,
    repository link, project + cohort tag -- with no vote/score/pass badge (owner
    feedback: the badge is redundant once only passed submissions render here) and
    hidden entirely for a family with no real *passed* submissions.
    """

    def setUp(self):
        self.family = Course.objects.create(slug="gallery-course", title="Gallery Course")
        self.cohort = make_cohort(self.family, 2025, project_count=1)
        self.project = self.cohort.project_set.get()
        self.url = reverse("course_family", args=[self.family.slug])
        self._count = 0

    def add_submission(
        self, *, cohort=None, project=None, volunteer=False, passed=True, showcase=True, user=None
    ):
        cohort = cohort or self.cohort
        project = project or cohort.project_set.first()
        self._count += 1
        if user is None:
            user = User.objects.create_user(username=f"gallery-learner-{self._count}")
        enrollment, _ = Enrollment.objects.get_or_create(student=user, course=cohort)
        submission = ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=enrollment,
            github_link=f"https://github.com/example/gallery-repo-{self._count}",
            volunteer_review_only=volunteer,
            passed=passed,
        )
        if showcase:
            self.enrich(submission)
        return submission

    def enrich(self, submission, **fields):
        repo = submission.github_link.removeprefix("https://github.com/")
        defaults = {
            "title": f"Taxi Trip Pipeline {self._count}",
            "card_summary": "Batch pipeline for taxi trips.",
            "confidence": "high",
            "availability": "live",
            "showcase_ok": True,
        }
        values = {**defaults, **fields}
        if (
            values["confidence"] != "high"
            or fields.get("is_unavailable")
            or fields.get("is_coursework")
        ):
            values["showcase_ok"] = fields.get("showcase_ok", False)
        enrichment, _ = ProjectRepoEnrichment.objects.update_or_create(
            repo_lower=repo.lower(), defaults={"repo": repo, **values}
        )
        return enrichment

    def shown(self, response=None):
        response = response or self.client.get(self.url)
        return [row.id for row in response.context["family_gallery_submissions"]]

    def test_global_showcase_read_is_shared_and_invalidates_on_eligibility_change(self):
        from courses.views.course_page_context import _showcase_keys

        self.add_submission()
        enrichment = ProjectRepoEnrichment.objects.get()
        with self.assertNumQueries(1) as reads:
            self.assertIn(enrichment.repo_lower, _showcase_keys())
        self.assertNotIn("ORDER BY", reads[0]["sql"].upper())
        with self.assertNumQueries(0):
            self.assertIn(enrichment.repo_lower, _showcase_keys())
        enrichment.showcase_ok = False
        enrichment.save(update_fields=["showcase_ok"])
        self.assertNotIn(enrichment.repo_lower, _showcase_keys())

    def test_project_summary_is_its_own_chapter_after_who_its_for(self):
        self.add_submission()
        self.family.starting_point = "You are new to the field."
        self.family.project_summary = (
            "Learners ship an end-to-end <b>pipeline</b>.\n\nPeers review it."
        )
        self.family.save(update_fields=["starting_point", "project_summary"])

        response = self.client.get(self.url)
        body = response.content.decode()
        start = body.index('id="course-project-heading"')
        chapter = body[start : body.index("</section>", start)]

        # The course repository's words, escaped, one paragraph per block.
        self.assertIn("<p>Learners ship an end-to-end &lt;b&gt;pipeline&lt;/b&gt;.</p>", chapter)
        self.assertIn("<p>Peers review it.</p>", chapter)
        # Prose only: the page's one action stays registration.
        self.assertNotIn("<a ", chapter)
        self.assertLess(body.index('id="audience-heading"'), start)
        # The proof chapter no longer repeats the summary.
        section = self.proof_section(response)
        self.assertNotIn("Learners ship", section)
        self.assertIn("1 project submitted by learners so far", section)
        # The chapter is the same frame as every other: no drawing of its own.
        self.assertNotIn("course-projects-built", section)

    def test_a_project_is_a_program_row_not_a_proof_section(self):
        project = self.cohort.project_set.first()
        assert project is not None
        project.instructions_url = "https://github.com/example/course/blob/main/project.md"
        project.save(update_fields=["instructions_url"])

        response = self.client.get(self.url)

        # The project is a row of the one program list; the learner-work
        # proof chapter stays hidden when there is nothing built to show.
        self.assertTrue(any(row.brief_url for row in response.context["family_syllabus_rows"]))
        rows = response.context["family_marketing"].sections[0].rows
        self.assertEqual([row.kind for row in rows if row.kind == "project"], ["project"])
        self.assertNotContains(response, 'id="built-heading"')
        self.assertNotContains(response, 'id="project-heading"')
        self.assertNotContains(response, 'id="course-project-heading"')

    def test_built_section_without_a_summary_states_the_real_count_only(self):
        self.add_submission()

        response = self.client.get(self.url)
        section = self.proof_section(response)

        self.assertNotIn('class="family-built-lede"', section)
        self.assertIn("1 project submitted by learners so far", section)

    def proof_section(self, response) -> str:
        """The rendered "Learner projects" section, markup only."""

        body = response.content.decode()
        start = body.index('id="built-heading"')
        return body[start : body.index("</section>", start)]

    def test_inline_gallery_shows_title_repository_submitter_and_cohort_tag(self):
        submission = self.add_submission()

        response = self.client.get(self.url)

        self.assertContains(response, 'class="card-grid card-grid-2 family-proof-gallery"')
        self.assertContains(
            response,
            'class="card family-proof-card interactive-card interactive-lift"',
        )
        self.assertContains(response, submission.enrollment.display_name)
        self.assertContains(response, submission.github_link)
        # The title is the link; no redundant owner/repo line beneath it.
        self.assertContains(response, ">Taxi Trip Pipeline 1</a>")
        self.assertNotContains(response, "family-proof-repo")
        self.assertContains(response, f"· {self.cohort.identifier} cohort")
        self.assertContains(
            response,
            reverse(
                "cohort_leaderboard_score_breakdown",
                kwargs={
                    "course_slug": self.family.slug,
                    "cohort_identifier": self.cohort.identifier,
                    "enrollment_id": submission.enrollment.id,
                },
            ),
        )
        # Owner feedback: no vote count, score or "Passed"/"Not passed" badge.
        section = self.proof_section(response)
        self.assertNotIn("vote</span>", section)
        self.assertNotIn("score</span>", section)
        self.assertNotIn("status-pill", section)
        self.assertNotIn(">Passed<", section)
        self.assertNotIn(">Not passed<", section)

    def test_a_tree_path_submission_card_never_shows_tree(self):
        submission = self.add_submission(showcase=False)
        submission.github_link = (
            "https://github.com/example/gallery-repo-1/tree/main/projects/final"
        )
        submission.save(update_fields=["github_link"])
        # A folder submission is showcased on its own folder row, never on
        # the row of the repository around it.
        ProjectRepoEnrichment.objects.create(
            repo="example/gallery-repo-1/projects/final",
            repo_lower="example/gallery-repo-1/projects/final",
            title="Churn Prediction",
            title_source="readme",
            card_summary="Batch pipeline for taxi trips.",
            confidence="high",
            availability="live",
            showcase_ok=True,
        )

        section = self.proof_section(self.client.get(self.url))

        self.assertIn(">Churn Prediction</a>", section)
        self.assertNotIn("family-proof-repo", section)
        # The link still opens the submitted path; no visible text names it.
        self.assertNotIn(">tree", section)
        self.assertNotIn("projects/final<", section)

    def test_a_card_shows_the_summary_and_up_to_three_topics(self):
        submission = self.add_submission()
        self.enrich(submission, topics="dbt,bigquery,airflow,kafka")

        section = self.proof_section(self.client.get(self.url))

        self.assertIn('<p class="archive-summary">Batch pipeline for taxi trips.</p>', section)
        self.assertIn('<span class="chip chip-plain">airflow</span>', section)
        self.assertNotIn(">kafka<", section)

    def test_only_showcase_rows_take_a_card(self):
        low = self.add_submission()
        self.enrich(low, confidence="low")
        coursework = self.add_submission()
        self.enrich(coursework, is_coursework=True)
        gone = self.add_submission()
        self.enrich(gone, availability="repo no longer exists (404)", is_unavailable=True)
        self.add_submission(showcase=False)
        good = self.add_submission()

        # Fewer than four eligible: fewer cards, never a filler.
        self.assertEqual(self.shown(), [good.id])

    def test_unpassed_and_volunteer_submissions_never_take_a_card(self):
        self.add_submission(passed=False)
        self.add_submission(volunteer=True)

        response = self.client.get(self.url)

        self.assertEqual(self.shown(response), [])
        self.assertContains(response, 'id="built-heading"')
        self.assertNotContains(response, 'class="card family-proof-card')

    def test_one_card_per_learner_and_per_repository(self):
        learner = User.objects.create_user(username="prolific")
        self.add_submission(user=learner)
        second = self.add_submission(user=learner)
        resubmitted = self.add_submission()
        twin = self.add_submission(showcase=False)
        twin.github_link = resubmitted.github_link
        twin.save(update_fields=["github_link"])

        shown = self.shown()

        self.assertEqual(shown, [twin.id, second.id])

    def test_highest_scored_projects_lead_the_showcase(self):
        low = self.add_submission()
        mid = self.add_submission()
        top = self.add_submission()
        ProjectSubmission.objects.filter(pk=low.pk).update(project_score=10)
        ProjectSubmission.objects.filter(pk=mid.pk).update(project_score=20)
        ProjectSubmission.objects.filter(pk=top.pk).update(project_score=30)

        self.assertEqual(self.shown(), [top.id, mid.id, low.id])

    def test_showcase_card_places_byline_above_clickable_facet_chips(self):
        from courses.models import ProjectRepoFacet

        submission = self.add_submission()
        enrichment = self.enrich(submission)
        ProjectRepoFacet.objects.create(
            enrichment=enrichment, key="cloud", value="gcp", confidence="high"
        )

        section = self.proof_section(self.client.get(self.url))

        self.assertIn('class="chip chip-plain family-proof-chip"', section)
        self.assertIn(f"/courses/projects?course={self.family.slug}&amp;cloud=gcp", section)
        self.assertLess(
            section.index('class="family-proof-byline"'),
            section.index('class="family-proof-topics"'),
        )

    def test_the_newest_cohort_leads_and_older_cohorts_fill(self):
        older = self.add_submission()
        newer_cohort = make_cohort(self.family, 2026, project_count=1)
        newer = self.add_submission(cohort=newer_cohort)

        self.assertEqual(self.shown(), [newer.id, older.id])

    def test_the_pick_rotates_weekly_and_is_stable_within_a_week(self):
        pool = list(range(30))

        week_one = showcase_pick(pool, seed="1:2026-W49")

        self.assertEqual(week_one, showcase_pick(pool, seed="1:2026-W49"))
        self.assertEqual(len(week_one), FAMILY_GALLERY_PREVIEW_LIMIT)
        self.assertTrue(all(item < FAMILY_SHOWCASE_POOL for item in week_one))
        self.assertEqual(week_one, sorted(week_one))
        weeks = {tuple(showcase_pick(pool, seed=f"1:2026-W{week:02d}")) for week in range(1, 9)}
        self.assertGreater(len(weeks), 1)

    def test_inline_gallery_caps_at_four_even_with_more_eligible_submissions(self):
        for _ in range(9):
            self.add_submission()

        response = self.client.get(self.url)

        self.assertEqual(len(response.context["family_gallery_submissions"]), 4)
        self.assertEqual(
            response.content.decode().count('class="card family-proof-card'),
            4,
        )


class CourseFamilyFaqPreviewTests(TestCase):
    """The family landing page's real-FAQ preview (issue: real questions, not a bare link)."""

    def test_family_with_no_faq_document_and_no_legacy_link_shows_no_panel(self):
        family = Course.objects.create(slug="no-faq-family", title="No FAQ Family")

        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertNotContains(response, "Questions before you start?")

    def test_family_with_no_matching_document_falls_back_to_the_legacy_link(self):
        family = Course.objects.create(
            slug="legacy-faq-family",
            title="Legacy FAQ Family",
            faq_document_url="https://example.invalid/legacy-course-faq",
        )

        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertContains(response, "Questions before you start?")
        self.assertContains(response, 'href="https://example.invalid/legacy-course-faq"')
        self.assertNotContains(response, 'class="faq-list-item"')

    def test_family_matching_a_real_faq_document_shows_real_questions_inline(self):
        from content.faq_data import faq_course, faq_questions, render_faq_answer

        # "ml-zoomcamp" is the family slug; its real FAQ document is published
        # under the FAQ's own slug, "machine-learning-zoomcamp" (content.faq_data
        # .FAQ_COURSE_SLUG_BY_FAMILY_SLUG) -- exercising the alias, not just a
        # family whose slug happens to match its FAQ document directly.
        family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        document = faq_course("machine-learning-zoomcamp")
        self.assertIsNotNone(document)
        assert document is not None
        first_question = faq_questions(document)[0]

        response = self.client.get(reverse("course_family", args=[family.slug]))
        body = response.content.decode()

        self.assertContains(response, "Questions before you start?")
        self.assertContains(response, first_question["question"])
        self.assertIn(render_faq_answer(first_question), body)
        self.assertContains(response, 'href="/courses/ml-zoomcamp/faq"')
        self.assertContains(response, "See the full course FAQ")
        # The preview is bounded, not the whole document, however many
        # questions the real FAQ carries.
        self.assertLessEqual(body.count('class="faq-list-item"'), 5)

    def test_quick_faq_answers_fill_a_real_course_with_no_synced_document(self):
        # A real course (has a visible cohort) whose FAQ hasn't been synced and
        # carries no legacy link either used to show no FAQ panel at all --
        # exactly today's ml-zoomcamp gap. The catalogue's own objection
        # answers (free, hours, late join, certificate) now fill it.
        family = Course.objects.create(slug="unsynced-course", title="Unsynced Course")
        make_cohort(family, 2026)

        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertContains(response, "Questions before you start?")
        self.assertContains(response, "Is it really free?")
        self.assertContains(response, "Can I join after a cohort starts?")
        self.assertContains(response, "How much time do I need?")
        self.assertContains(response, "Do I get a certificate?")
        # No document and no legacy link means nothing real to send them to.
        self.assertNotContains(response, "See the full course FAQ")

    def application_landing(self, *, campaign_open: bool = True):
        """GET the landing of an application course: an approval-walled 2026 cohort."""

        family = Course.objects.create(slug="application-course", title="Application Course")
        cohort = make_cohort(family, 2026)
        cohort.requires_registration_approval = True
        cohort.save(update_fields=["requires_registration_approval"])
        if campaign_open:
            RegistrationCampaign.objects.create(
                slug="application-course",
                title=family.title,
                edition_label="2026 cohort",
                current_course=cohort,
                requires_approval=True,
            )
        return self.client.get(reverse("course_family", args=[family.slug]))

    def test_an_open_course_keeps_the_catalogue_late_joining_answer(self):
        family = Course.objects.create(slug="open-course", title="Open Course")
        make_cohort(family, 2026)

        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertContains(response, "Can I join after a cohort starts?")
        self.assertContains(response, "Yes, while it is still running.")
        self.assertNotContains(response, "Applications are currently open")

    def test_an_application_course_answers_late_joining_with_its_application(self):
        # "Yes, while it is still running" promised plain late joining of a
        # cohort that is joined through a reviewed application (intake
        # f23cd3c7): the answer names the open applications instead, and no
        # cutoff date.
        response = self.application_landing()

        self.assertContains(response, "Can I join after a cohort starts?")
        body = " ".join(response.content.decode().split())
        self.assertIn(
            "Applications are currently open for the 2026 cohort, and approved late "
            "joiners can use the recordings and submit work that is still open.",
            body,
        )
        self.assertNotIn("Yes, while it is still running.", body)
        self.assertNotIn("are open until", body)

    def test_a_closed_application_course_does_not_promise_late_joining(self):
        # The application campaign is gone (a cutoff passed): neither the
        # catalogue's "join while it runs" nor "applications are currently
        # open" may be said, in the questions or in their structured data.
        response = self.application_landing(campaign_open=False)

        self.assertContains(response, "Questions before you start?")
        self.assertContains(response, "Is it really free?")
        self.assertNotContains(response, "Can I join after a cohort starts?")
        self.assertNotContains(response, "Yes, while it is still running.")
        self.assertNotContains(response, "Applications are currently open")

    def test_quick_faq_answers_are_omitted_for_a_family_with_no_real_cohort(self):
        # Guards the empty-family case above: the fallback is for a real
        # course, not a stub family record with nothing running.
        family = Course.objects.create(slug="stub-family", title="Stub Family")

        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertNotContains(response, "Questions before you start?")
        self.assertNotContains(response, "Is it really free?")

    def test_quick_faq_answers_link_to_the_legacy_faq_when_one_exists(self):
        family = Course.objects.create(
            slug="unsynced-with-link",
            title="Unsynced With Link",
            faq_document_url="https://example.invalid/unsynced-with-link",
        )
        make_cohort(family, 2026)

        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertContains(response, "Is it really free?")
        self.assertContains(response, 'href="https://example.invalid/unsynced-with-link"')
        self.assertContains(response, "See the full course FAQ")

    def test_faq_closes_the_page_as_its_own_unboxed_section(self):
        # Owner feedback (2026-09): the FAQ used to sit boxed mid-page,
        # inside the editions section; it is now the last content section,
        # framed like the /courses catalogue's own FAQ band (band-head plus
        # heading), not a bordered panel.
        family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        cohort = make_cohort(family, 2026, project_count=1)
        user = User.objects.create_user(username="faq-order-learner")
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        project = cohort.project_set.first()
        assert project is not None
        ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=enrollment,
            github_link="https://github.com/example/learner-project",
        )

        response = self.client.get(reverse("course_family", args=[family.slug]))
        body = response.content.decode()

        self.assertContains(response, 'class="faq family-chapter family-faq"')
        self.assertNotContains(response, 'class="panel panel-lavender panel-outlined family-faq"')
        self.assertContains(response, 'id="faq-heading"')
        # Last public content section: after "Learner projects",
        # before the closing CTA.
        # "Previous cohorts", when a cohort is over, comes after the FAQ.
        if 'id="editions-heading"' in body:
            self.assertLess(body.index('id="faq-heading"'), body.index('id="editions-heading"'))
        self.assertLess(
            body.index('id="built-heading"'),
            body.index('id="faq-heading"'),
        )

    def test_quick_faq_answers_do_not_repeat_a_question_the_real_document_already_asks(self):
        family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        make_cohort(family, 2026)

        response = self.client.get(reverse("course_family", args=[family.slug]))
        body = response.content.decode()

        # The real synced document's first five questions (general orientation)
        # don't mention a certificate, so the quick answer still appears...
        self.assertIn("Do I get a certificate?", body)
        # ...but none of the quick items duplicate a question the real preview
        # already shows.
        from content.faq_data import faq_course, faq_questions

        document = faq_course("machine-learning-zoomcamp")
        assert document is not None
        previewed = {question["question"] for question in faq_questions(document)[:5]}
        common = (
            "Is it really free?",
            "Can I join after a cohort starts?",
            "How much time do I need?",
            "Do I get a certificate?",
        )
        quick_questions = {question for question in common if question in body}
        self.assertEqual(previewed & quick_questions, set())
        # Each question is drawn once: a common item is dropped, not repeated.
        for question in quick_questions:
            self.assertEqual(body.count(f">{question}</h3>"), 1)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInFamilyBudgetTests(TestCase):
    """A prod-like signed-in family landing stays within its read budgets.

    The viewer is enrolled and registered in the front cohort, holds an
    unconfirmed registration on another campaign, and has a complete
    profile and an invite code -- the shape production's ``auth=user``
    evidence measures.  The public half is shared-cached, so a warm render
    is the session and account loads, the page-cache generations, the one
    shared page value, and the two viewer snapshots; the per-row cohort
    links are plain strings, never a ``{% url %}`` pass each.
    """

    #: Warm signed-in render budget (this environment: DatabaseCache-backed
    #: anonymous pages, LocMem default).  Production counts Redis round
    #: trips instead of statements, but the same reads are what must stay
    #: bounded: session, account, generations, shared page, two snapshots.
    SQL_BUDGET = 7
    CACHE_BUDGET = 5

    def setUp(self):
        self.family = Course.objects.create(slug="budget-course", title="Budget Course")
        today = timezone.localdate()
        self.cohort = make_cohort(
            self.family, 2026, start_date=today - timedelta(days=30), project_count=1
        )
        Cohort.objects.filter(pk=self.cohort.pk).update(end_date=today + timedelta(days=60))
        project = self.cohort.project_set.get()
        project.submission_due_date = timezone.now() + timedelta(days=20)
        project.peer_review_due_date = timezone.now() + timedelta(days=27)
        project.save(update_fields=["submission_due_date", "peer_review_due_date"])
        # Two finished editions: the state-driven "Previous cohorts" pills.
        for year in (2024, 2025):
            past = make_cohort(self.family, year, start_date=today - timedelta(days=700))
            Cohort.objects.filter(pk=past.pk).update(finished=True)
        # A self-paced edition: the self-paced card's own way in.  Dated
        # older than the running cohort so the family's state stays the
        # live one, not the self-paced-only one.
        self_paced = make_cohort(self.family, 2023, start_date=today - timedelta(days=700))
        Cohort.objects.filter(pk=self_paced.pk).update(
            delivery_mode=DeliveryMode.SELF_PACED, finished=False
        )
        self.self_paced = Cohort.objects.get(pk=self_paced.pk)
        self.campaign = RegistrationCampaign.objects.create(
            slug="budget-course",
            title=self.family.title,
            current_course=self.cohort,
        )
        other = Course.objects.create(slug="budget-other", title="Budget Other")
        other_cohort = make_cohort(other, 2026)
        other_campaign = RegistrationCampaign.objects.create(
            slug="budget-other", title=other.title, current_course=other_cohort
        )
        self.user = User.objects.create_user(username="budget-learner", email="budget@example.com")
        Enrollment.objects.create(student=self.user, course=self.cohort)
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.user,
            email=self.user.email,
            email_normalized=self.user.email.lower(),
            name="Budget Learner",
            country="DE",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            email_confirmation_confirmed_at=timezone.now(),
        )
        CourseRegistration.objects.create(
            campaign=other_campaign,
            course=other_cohort,
            user=self.user,
            email=self.user.email,
            email_normalized=self.user.email.lower(),
            name="Budget Learner",
            country="DE",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=False,
        )
        from courses.services.invite_links import invite_code_for

        invite_code_for(self.user)
        self.client.force_login(self.user)
        self.url = reverse("course_family", args=[self.family.slug])

    def _warm(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_warm_signed_in_render_stays_within_budget(self):
        self._warm()
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        viewer_reads = [
            s
            for s in sql
            if 'FROM "courses_courseregistration"' in s or 'FROM "courses_enrollment"' in s
        ]
        # At most the two viewer snapshots (0 when the per-learner state value
        # serves them warm); nothing else reads the member's own course rows on
        # this page.
        self.assertLessEqual(len(viewer_reads), 2, sql)
        self.assertLessEqual(len(captured), self.SQL_BUDGET, sql)
        self.assertLessEqual(calls.total, self.CACHE_BUDGET, calls)

    def test_registered_panel_reuses_shared_campaigns_on_a_cold_worker(self):
        from core.ttl_cache import MonotonicTTLCache, TieredTTLCache, _registered_caches

        # A registered learner without an enrollment sees the completed panel.
        Enrollment.objects.filter(student=self.user, course=self.cohort).delete()
        suggested_family = Course.objects.create(slug="budget-suggested", title="Budget Suggested")
        suggested = RegistrationCampaign.objects.create(
            slug="budget-suggested",
            title=suggested_family.title,
            current_course=make_cohort(
                suggested_family, 2026, start_date=timezone.localdate() + timedelta(days=30)
            ),
        )
        self.campaign.suggested_campaigns.add(suggested)
        self._warm()

        for registered_cache in _registered_caches:
            if isinstance(registered_cache, (MonotonicTTLCache, TieredTTLCache)):
                registered_cache.clear()

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.url)

        self.assertEqual(response.context["registration_state"], "done")
        self.assertIn(
            suggested.pk,
            [item.campaign.pk for item in response.context["registration_also_open"]],
        )
        sql = [query["sql"] for query in captured.captured_queries]
        for statement in sql:
            self.assertNotIn('"courses_registrationcampaign_suggested_campaigns"', statement)
            self.assertFalse(
                'FROM "courses_courseregistration"' in statement and "COUNT(" in statement,
                statement,
            )

    def test_approval_member_panel_reuses_shared_count_on_a_cold_worker(self):
        from django.test import Client

        from core.ttl_cache import MonotonicTTLCache, TieredTTLCache, _registered_caches

        Cohort.objects.filter(pk=self.cohort.pk).update(
            start_date=timezone.localdate() + timedelta(days=21)
        )
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])
        applicant = User.objects.create_user(
            username="budget-applicant", email="applicant@example.com"
        )
        applicant_client = Client()
        applicant_client.force_login(applicant)
        self.assertEqual(applicant_client.get(self.url).status_code, 200)
        self.assertEqual(applicant_client.get(self.url).status_code, 200)

        for registered_cache in _registered_caches:
            if isinstance(registered_cache, (MonotonicTTLCache, TieredTTLCache)):
                registered_cache.clear()

        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = applicant_client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["registration_state"], "member")
        self.assertIn("1 registered", response.context["registration_state_sentence"])
        sql = [query["sql"] for query in captured.captured_queries]
        for statement in sql:
            self.assertFalse(
                'FROM "courses_courseregistration"' in statement and "COUNT(" in statement,
                statement,
            )
        self.assertLessEqual(len(captured), self.SQL_BUDGET, sql)
        self.assertLessEqual(calls.total, self.CACHE_BUDGET + 2, calls)

    def test_delivery_context_reuses_shared_family_cohorts_on_a_cold_worker(self):
        from django.test import RequestFactory

        from core.request_cache import bind_request_memo, reset_request_memo
        from core.ttl_cache import MonotonicTTLCache, TieredTTLCache, _registered_caches
        from courses.services.course_context import resolve_delivery_context

        rf = RequestFactory()
        path = f"/courses/{self.family.slug}/01-intro"
        for _ in range(2):
            token = bind_request_memo(path)
            try:
                request = rf.get(path)
                request.user = self.user
                first = resolve_delivery_context(request, self.family)
                assert first.cohort is not None
                self.assertEqual(first.cohort.pk, self.cohort.pk)
            finally:
                reset_request_memo(token)

        for registered_cache in _registered_caches:
            if isinstance(registered_cache, (MonotonicTTLCache, TieredTTLCache)):
                registered_cache.clear()

        token = bind_request_memo(path)
        try:
            request = rf.get(path)
            request.user = self.user
            with CaptureQueriesContext(connection) as captured:
                resolved = resolve_delivery_context(request, self.family)
        finally:
            reset_request_memo(token)

        assert resolved.cohort is not None
        self.assertEqual(resolved.cohort.pk, self.cohort.pk)
        app_sql = [
            query["sql"]
            for query in captured.captured_queries
            if "django_anonymous_page_cache" not in query["sql"]
        ]
        self.assertEqual(app_sql, [])

    def test_viewer_snapshot_costs_two_statements_once(self):
        from core.request_cache import bind_request_memo, reset_request_memo

        self._warm()
        token = bind_request_memo()
        try:
            with CaptureQueriesContext(connection) as captured:
                enrollments, registrations = viewer_snapshot(self.user)
            self.assertLessEqual(len(captured), 2, [q["sql"] for q in captured.captured_queries])
            self.assertTrue(enrollments)
            self.assertTrue(registrations)
            with CaptureQueriesContext(connection) as repeat:
                viewer_snapshot(self.user)
            self.assertEqual(len(repeat), 0, [q["sql"] for q in repeat.captured_queries])
        finally:
            reset_request_memo(token)

    def test_edition_links_come_precomputed(self):
        """The pills and rows render plain strings, not a ``{% url %}`` tag each."""

        self._warm()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        for edition in response.context["family_course_state"].past_editions:
            expected = f"/courses/{self.family.slug}/{edition.cohort.identifier}"
            self.assertEqual(edition.cohort.cohort_page_url, expected)
            self.assertContains(response, f'href="{expected}"')
        self_paced_url = response.context["family_self_paced_url"]
        self.assertEqual(
            self_paced_url, f"/courses/{self.family.slug}/{self.self_paced.identifier}"
        )
        self.assertContains(response, f'href="{self_paced_url}"')

    def test_precomputed_paths_match_the_urlconf(self):
        """The f-string paths name the same routes the URLconf serves."""

        from courses.views.course import _family_cohort_path

        self.assertEqual(
            _family_cohort_path(self.family.slug, self.cohort.identifier),
            reverse("cohort", args=[self.family.slug, self.cohort.identifier]),
        )

    def test_no_per_row_reverses_remain_in_the_family_shell(self):
        """The per-request shell renders no cohort ``{% url %}`` tags at all."""

        for name in (
            "course_family.html",
            "_family_join_cards.html",
            "_family_primary_action.html",
        ):
            source = (
                Path(__file__).resolve().parents[2] / "courses" / "templates" / "courses" / name
            ).read_text(encoding="utf-8")
            self.assertNotIn("{% url 'cohort'", source, name)


class FamilyHeroSummaryTests(TestCase):
    """``Course.hero_summary`` draws one answer-first paragraph under the lede."""

    SUMMARY = (
        "LLM Zoomcamp is a free 11-week course by Alexey Grigorev at DataTalks.Club "
        "where you build an LLM application with vector search, agentic RAG, "
        "evaluation and monitoring. Start self-paced today, certificate in the live cohort."
    )

    def test_summary_renders_under_the_lede_only_where_the_family_has_one(self) -> None:
        llm = Course.objects.create(
            slug="llm-zoomcamp",
            title="LLM Zoomcamp",
            outcome="Build, evaluate, and monitor production LLM applications.",
            hero_summary=self.SUMMARY,
        )
        make_cohort(llm, 2026)
        other = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            outcome="Learn data engineering from scratch.",
        )
        make_cohort(other, 2026)

        body = self.client.get(reverse("course_family", args=["llm-zoomcamp"])).content.decode()
        lede_html = (
            '<p class="course-hero-lede">'
            "Build, evaluate, and monitor production LLM applications.</p>"
        )
        summary_html = f'<p class="course-hero-summary">{self.SUMMARY}</p>'
        self.assertIn(summary_html, body)
        self.assertLess(body.index(lede_html), body.index(summary_html))
        self.assertLess(body.index(summary_html), body.index('class="registration-state'))

        other_response = self.client.get(reverse("course_family", args=["de-zoomcamp"]))
        self.assertNotContains(other_response, "course-hero-summary")


class AiDevToolsHeroSummaryMigrationTests(TestCase):
    """Migration 0085 seeds the AI Dev Tools summary only where none is curated."""

    def test_seeds_only_the_ai_dev_tools_family_without_a_summary(self) -> None:
        from django.apps import apps as django_apps

        migration = importlib.import_module("courses.migrations.0085_ai_dev_tools_hero_summary")
        aidev = Course.objects.create(slug="ai-dev-tools-zoomcamp", title="AI Dev Tools Zoomcamp")
        make_cohort(aidev, 2026)
        curated = Course.objects.create(
            slug="llm-zoomcamp", title="LLM Zoomcamp", hero_summary="Curated."
        )

        migration.set_ai_dev_tools_summary(django_apps, None)

        aidev.refresh_from_db()
        curated.refresh_from_db()
        self.assertEqual(aidev.hero_summary, migration.AI_DEV_TOOLS_SUMMARY)
        self.assertEqual(curated.hero_summary, "Curated.")
        body = self.client.get(
            reverse("course_family", args=["ai-dev-tools-zoomcamp"])
        ).content.decode()
        self.assertIn(f'<p class="course-hero-summary">{migration.AI_DEV_TOOLS_SUMMARY}</p>', body)
