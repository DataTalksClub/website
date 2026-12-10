from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    CurriculumFlowItem,
    CurriculumFormat,
    Enrollment,
    Homework,
    HomeworkState,
    Module,
    Project,
    ProjectState,
    SharedCurriculum,
    SharedModule,
    Unit,
    User,
)


class CoursePageCurriculumRenderingTests(TestCase):
    def make_cohort(self, slug, curriculum_format):
        course_family = Course.objects.create(
            slug=f"{slug}-family",
            title=f"{slug.title()} Family",
        )
        return Cohort.objects.create(
            course=course_family,
            slug=slug,
            title=f"{slug.title()} Cohort",
            description="A curriculum rendering fixture.",
            curriculum_format=curriculum_format,
        )

    def make_homework(self, cohort, slug, title, days_due):
        return Homework.objects.create(
            course=cohort,
            slug=slug,
            title=title,
            description=f"{title} description.",
            due_date=timezone.now() + timedelta(days=days_due),
            state=HomeworkState.OPEN.value,
        )

    def make_project(self, cohort, slug, title, state, days_due):
        now = timezone.now()
        return Project.objects.create(
            course=cohort,
            slug=slug,
            title=title,
            state=state,
            submission_due_date=now + timedelta(days=days_due),
            peer_review_due_date=now + timedelta(days=days_due + 1),
        )

    def course_response(self, cohort):
        return self.client.get(
            reverse(
                "cohort",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                },
            )
        )

    def test_legacy_cohort_keeps_homework_then_projects_sections(self):
        cohort = self.make_cohort("legacy-rendering", CurriculumFormat.LEGACY)
        self.make_homework(cohort, "legacy-homework", "Legacy Homework", 3)
        self.make_project(
            cohort,
            "legacy-project",
            "Legacy Project",
            ProjectState.COLLECTING_SUBMISSIONS.value,
            5,
        )

        response = self.course_response(cohort)
        page = response.content.decode("utf-8")

        self.assertFalse(response.context["is_module_curriculum"])
        self.assertEqual(response.context["curriculum_flow"], ())
        self.assertContains(response, 'id="homework-heading"')
        self.assertContains(response, 'id="projects-heading"')
        self.assertLess(page.index('id="homework-heading"'), page.index('id="projects-heading"'))
        self.assertNotContains(response, 'id="curriculum-flow-heading"')
        self.assertNotContains(response, 'class="row-list course-flow"')

    def test_module_flow_orders_modules_projects_and_terminal_homework(self):
        cohort = self.make_cohort("module-rendering", CurriculumFormat.MODULES)
        homework_a = self.make_homework(
            cohort,
            "module-a-homework",
            "Module A Homework",
            3,
        )
        homework_b = self.make_homework(
            cohort,
            "module-b-homework",
            "Module B Homework",
            7,
        )
        project_x = self.make_project(
            cohort,
            "project-x",
            "Project X",
            ProjectState.COLLECTING_SUBMISSIONS.value,
            5,
        )
        project_y = self.make_project(
            cohort,
            "project-y",
            "Project Y",
            ProjectState.COMPLETED.value,
            9,
        )

        module_a = Module.objects.create(
            cohort=cohort,
            position=10,
            slug="module-a",
            title="Module A",
            link="https://example.invalid/module-a",
            terminal_homework=homework_a,
        )
        Unit.objects.create(
            module=module_a,
            position=20,
            slug="module-a-unit-2",
            title="Module A Unit 2",
            link="https://example.invalid/module-a-unit-2",
        )
        Unit.objects.create(
            module=module_a,
            position=10,
            slug="module-a-unit-1",
            title="Module A Unit 1",
            link="https://example.invalid/module-a-unit-1",
        )
        module_b = Module.objects.create(
            cohort=cohort,
            position=30,
            slug="module-b",
            title="Module B",
            terminal_homework=homework_b,
        )
        Unit.objects.create(
            module=module_b,
            position=20,
            slug="module-b-unit-2",
            title="Module B Unit 2",
        )
        Unit.objects.create(
            module=module_b,
            position=10,
            slug="module-b-unit-1",
            title="Module B Unit 1",
        )

        CurriculumFlowItem.objects.create(cohort=cohort, position=10, module=module_a)
        CurriculumFlowItem.objects.create(cohort=cohort, position=20, project=project_x)
        CurriculumFlowItem.objects.create(cohort=cohort, position=30, module=module_b)
        CurriculumFlowItem.objects.create(cohort=cohort, position=40, project=project_y)

        response = self.course_response(cohort)
        page = response.content.decode("utf-8")
        main = page[page.index("<main") : page.index("</main>")]
        flow = response.context["curriculum_flow"]

        self.assertTrue(response.context["is_module_curriculum"])
        self.assertEqual(
            [(item.kind, item.position) for item in flow],
            [("module", 10), ("project", 20), ("module", 30), ("project", 40)],
        )
        self.assertEqual(
            [item.title for item in flow[0].units],
            ["Module A Unit 1", "Module A Unit 2"],
        )
        self.assertEqual(
            [item.title for item in flow[2].units],
            ["Module B Unit 1", "Module B Unit 2"],
        )
        self.assertIs(flow[0].homework, response.context["homeworks"][0])
        self.assertIs(flow[2].homework, response.context["homeworks"][1])

        self.assertContains(response, 'id="curriculum-flow-heading"')
        self.assertContains(response, ">Course modules</h2>")
        # One compact row per module: no "Homework" label and no status pill.
        self.assertNotContains(response, ">Homework</p>")
        self.assertContains(response, 'data-testid="course-flow-module"', count=2)
        self.assertNotContains(response, "Terminal homework")
        self.assertNotContains(response, 'id="projects-heading"')
        self.assertNotIn(">Projects</h2>", main)

        ordered_titles = (
            "Module A",
            "Module A Homework",
            "Project X",
            "Module B",
            "Module B Homework",
            "Project Y",
        )
        title_positions = [main.index(title) for title in ordered_titles]
        self.assertEqual(title_positions, sorted(title_positions))

        self.assertContains(
            response,
            reverse(
                "cohort_homework",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "homework_slug": homework_a.slug,
                },
            ),
        )
        self.assertContains(
            response,
            reverse(
                "cohort_module",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "module_slug": module_b.slug,
                },
            ),
        )
        self.assertContains(
            response,
            reverse(
                "cohort_project",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "project_slug": project_x.slug,
                },
            ),
        )
        self.assertContains(
            response,
            reverse(
                "cohort_project_results",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "project_slug": project_y.slug,
                },
            ),
        )
        # Anonymous guests see deadlines and links, never personal status pills
        # such as "Not submitted" or "Already scored" (site feedback 3.3).
        self.assertNotContains(response, "Not submitted")
        self.assertNotContains(response, "Already scored")
        self.assertNotContains(response, 'class="status-pill')
        self.assertContains(response, homework_a.due_date.strftime("%Y-%m-%d"))
        self.assertContains(response, project_x.submission_due_date.strftime("%Y-%m-%d"))
        self.assertContains(response, "data-deadline=")
        self.assertNotIn("<details", main)

    def make_unpublished_module_cohort(self):
        """A cohort its source has not published yet: drafted work, moving deadlines."""

        cohort = self.make_cohort("unpublished-rendering", CurriculumFormat.MODULES)
        cohort.visible = False
        cohort.save(update_fields=["visible"])
        homework = self.make_homework(cohort, "draft-homework", "Module A Homework [DRAFT]", 44)
        project = self.make_project(
            cohort,
            "draft-project",
            "Project Attempt 1",
            ProjectState.COLLECTING_SUBMISSIONS.value,
            90,
        )
        module = Module.objects.create(
            cohort=cohort,
            position=10,
            slug="module-a",
            title="Module A",
            terminal_homework=homework,
        )
        CurriculumFlowItem.objects.create(cohort=cohort, position=10, module=module)
        CurriculumFlowItem.objects.create(cohort=cohort, position=20, project=project)
        return cohort

    def test_an_unpublished_cohort_shows_a_visitor_the_modules_alone(self):
        cohort = self.make_unpublished_module_cohort()

        response = self.course_response(cohort)

        # The syllabus is the course's own, published or not.  The assignments
        # are not final, so their links, deadlines and countdowns stay out of
        # the signed-out landing, and so does the feed a hidden cohort does not
        # serve.
        self.assertContains(response, "Module A</a>")
        self.assertNotContains(response, "[DRAFT]")
        self.assertNotContains(response, "Project Attempt 1")
        self.assertNotContains(response, ">Homework</p>")
        self.assertNotContains(response, 'class="time-left"')
        self.assertNotContains(response, "Calendar feed")
        self.assertNotContains(response, "All deadlines are shown in your timezone.")

    def test_an_unpublished_cohort_keeps_every_assignment_for_a_signed_in_learner(self):
        cohort = self.make_unpublished_module_cohort()
        User.objects.create_user(
            username="learner@example.invalid",
            email="learner@example.invalid",
            password="example-password",
        )
        self.client.login(username="learner@example.invalid", password="example-password")

        response = self.course_response(cohort)

        self.assertContains(response, "Module A</a>")
        self.assertContains(response, "Module A Homework [DRAFT]")
        self.assertContains(response, "Project Attempt 1")
        self.assertContains(response, 'class="time-left"')
        # The timezone note stays; the feed is served for a published cohort only.
        self.assertContains(response, "All deadlines are shown in your")
        self.assertNotContains(response, "Calendar feed")

    def test_an_unpublished_legacy_cohort_shows_a_visitor_no_assignment_tables(self):
        cohort = self.make_cohort("unpublished-legacy", CurriculumFormat.LEGACY)
        cohort.visible = False
        cohort.save(update_fields=["visible"])
        self.make_homework(cohort, "legacy-homework", "Legacy Homework", 3)
        self.make_project(
            cohort,
            "legacy-project",
            "Legacy Project",
            ProjectState.COLLECTING_SUBMISSIONS.value,
            5,
        )

        response = self.course_response(cohort)

        self.assertNotContains(response, 'id="homework-heading"')
        self.assertNotContains(response, 'id="projects-heading"')
        self.assertNotContains(response, "Legacy Homework")
        self.assertNotContains(response, "Legacy Project")

    def make_shared_cohort_with_projects(self, slug="shared-projects", *, visible=True):
        cohort = self.make_cohort(slug, CurriculumFormat.SHARED)
        if not visible:
            cohort.visible = False
            cohort.save(update_fields=["visible"])
        homework = self.make_homework(cohort, "hw-1", "Homework 1", 3)
        curriculum = SharedCurriculum.objects.create(course=cohort.course)
        shared_module = SharedModule.objects.create(
            curriculum=curriculum,
            position=10,
            slug="intro",
            title="Introduction",
        )
        CohortSharedModule.objects.create(
            cohort=cohort,
            shared_module=shared_module,
            position=10,
            terminal_homework=homework,
        )
        midterm = self.make_project(
            cohort,
            "midterm",
            "Midterm Project",
            ProjectState.PEER_REVIEWING.value,
            5,
        )
        capstone1 = self.make_project(
            cohort,
            "capstone1",
            "Capstone 1",
            ProjectState.CLOSED.value,
            15,
        )
        capstone2 = self.make_project(
            cohort,
            "capstone2",
            "Capstone 2",
            ProjectState.COLLECTING_SUBMISSIONS.value,
            25,
        )
        completed = self.make_project(
            cohort,
            "completed-project",
            "Completed Project",
            ProjectState.COMPLETED.value,
            35,
        )
        return cohort, (midterm, capstone1, capstone2, completed)

    def test_shared_cohort_renders_projects_section_after_course_modules(self):
        cohort, (midterm, capstone1, capstone2, completed) = self.make_shared_cohort_with_projects()

        response = self.course_response(cohort)
        page = response.content.decode("utf-8")
        main = page[page.index("<main") : page.index("</main>")]

        self.assertTrue(response.context["is_module_curriculum"])
        self.assertContains(response, 'id="curriculum-flow-heading"')
        self.assertContains(response, 'id="projects-heading"')
        self.assertLess(
            main.index('id="curriculum-flow-heading"'),
            main.index('id="projects-heading"'),
        )
        self.assertContains(response, "Midterm Project")
        self.assertContains(response, "Capstone 1")
        self.assertContains(response, "Capstone 2")
        self.assertContains(response, "Completed Project")
        self.assertContains(
            response,
            reverse(
                "cohort_projects_eval",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "project_slug": midterm.slug,
                },
            ),
        )
        self.assertContains(
            response,
            reverse(
                "cohort_project",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "project_slug": capstone2.slug,
                },
            ),
        )
        self.assertContains(
            response,
            reverse(
                "cohort_project_results",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "project_slug": completed.slug,
                },
            ),
        )
        # Closed project is listed with its deadline, without a submission link.
        self.assertContains(response, '<span class="course-row-title">Capstone 1</span>')
        self.assertContains(response, capstone1.submission_due_date.strftime("%Y-%m-%d"))
        # "See all submitted projects" is rendered once (inside Projects), not duplicated.
        self.assertEqual(main.count("See all submitted projects"), 1)
        # Anonymous guests see deadlines and links, never personal status pills.
        self.assertNotContains(response, 'class="status-pill')

    def test_shared_cohort_authenticated_learner_sees_project_states_and_progress(self):
        cohort, _ = self.make_shared_cohort_with_projects("shared-auth")
        user = User.objects.create_user(
            username="shared-learner@example.invalid",
            email="shared-learner@example.invalid",
            password="example-password",
        )
        Enrollment.objects.create(student=user, course=cohort)
        self.client.login(
            username="shared-learner@example.invalid",
            password="example-password",
        )

        response = self.course_response(cohort)

        self.assertContains(response, 'id="projects-heading"')
        self.assertContains(response, 'class="status-pill')
        self.assertContains(response, "Open")
        self.assertContains(response, "Closed")
        # Progress counts the 1 listed module homework + 4 listed projects = 5.
        self.assertEqual(response.context["submission_progress"].total, 5)

    def test_unpublished_shared_cohort_hides_projects_from_guests_and_shows_to_learners(self):
        cohort, _ = self.make_shared_cohort_with_projects(
            "shared-unpublished",
            visible=False,
        )

        guest_response = self.course_response(cohort)
        self.assertContains(guest_response, "Introduction</a>")
        self.assertNotContains(guest_response, 'id="projects-heading"')
        self.assertNotContains(guest_response, "Midterm Project")

        User.objects.create_user(
            username="unpublished-shared@example.invalid",
            email="unpublished-shared@example.invalid",
            password="example-password",
        )
        self.client.login(
            username="unpublished-shared@example.invalid",
            password="example-password",
        )
        learner_response = self.course_response(cohort)
        self.assertContains(learner_response, 'id="projects-heading"')
        self.assertContains(learner_response, "Midterm Project")

    def test_modules_cohort_renders_unplaced_projects_in_projects_section(self):
        cohort = self.make_cohort("modules-unplaced", CurriculumFormat.MODULES)
        homework = self.make_homework(cohort, "hw-1", "Homework 1", 3)
        placed = self.make_project(
            cohort,
            "placed-project",
            "Placed Project",
            ProjectState.COLLECTING_SUBMISSIONS.value,
            5,
        )
        unplaced = self.make_project(
            cohort,
            "unplaced-project",
            "Unplaced Project",
            ProjectState.PEER_REVIEWING.value,
            10,
        )
        module = Module.objects.create(
            cohort=cohort,
            position=10,
            slug="module-1",
            title="Module 1",
            terminal_homework=homework,
        )
        CurriculumFlowItem.objects.create(cohort=cohort, position=10, module=module)
        CurriculumFlowItem.objects.create(cohort=cohort, position=20, project=placed)

        response = self.course_response(cohort)
        page = response.content.decode("utf-8")
        main = page[page.index("<main") : page.index("</main>")]

        self.assertContains(response, 'id="projects-heading"')
        self.assertEqual(main.count("Placed Project"), 1)
        self.assertEqual(main.count("Unplaced Project"), 1)
        self.assertLess(main.index("Placed Project"), main.index('id="projects-heading"'))
        self.assertLess(main.index('id="projects-heading"'), main.index("Unplaced Project"))
        self.assertEqual([p.pk for p in response.context["section_projects"]], [unplaced.pk])

    def test_shared_cohort_renders_no_homework_modules_in_order_with_real_urls(self):
        cohort = self.make_cohort("2027", CurriculumFormat.SHARED)
        curriculum = SharedCurriculum.objects.create(course=cohort.course)
        specs = [
            (20, "workflow-orchestration", "Workflow Orchestration"),
            (10, "docker-terraform", "Docker and Terraform"),
            (30, "data-warehouse", "Data Warehouse"),
        ]
        modules_by_slug = {}
        for pos, slug, title in specs:
            shared_module = SharedModule.objects.create(
                curriculum=curriculum,
                position=pos,
                slug=slug,
                title=title,
            )
            CohortSharedModule.objects.create(
                cohort=cohort,
                shared_module=shared_module,
                position=pos,
                terminal_homework=None,
            )
            modules_by_slug[slug] = shared_module

        response = self.course_response(cohort)
        page = response.content.decode("utf-8")
        main = page[page.index("<main") : page.index("</main>")]
        flow = response.context["curriculum_flow"]

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_module_curriculum"])
        self.assertEqual(
            [item.module.slug for item in flow],
            ["docker-terraform", "workflow-orchestration", "data-warehouse"],
        )
        self.assertTrue(all(item.homework is None for item in flow))
        self.assertNotContains(response, ">Homework</p>")

        ordered_titles = (
            "Docker and Terraform",
            "Workflow Orchestration",
            "Data Warehouse",
        )
        positions = [main.index(title) for title in ordered_titles]
        self.assertEqual(positions, sorted(positions))

        for item in flow:
            expected_path = reverse(
                "shared_module",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "module_slug": item.module.slug,
                },
            )
            self.assertTrue(item.url.startswith(expected_path))
            self.assertContains(response, item.url)

        # Authenticated learner with an enrollment also renders cleanly without homework markup.
        user = User.objects.create_user(
            username="no-hw-learner@example.invalid",
            email="no-hw-learner@example.invalid",
            password="example-password",
        )
        Enrollment.objects.create(student=user, course=cohort)
        self.client.login(
            username="no-hw-learner@example.invalid",
            password="example-password",
        )
        auth_response = self.course_response(cohort)
        self.assertEqual(auth_response.status_code, 200)
        self.assertNotContains(auth_response, ">Homework</p>")
        self.assertIsNone(auth_response.context["submission_progress"])
