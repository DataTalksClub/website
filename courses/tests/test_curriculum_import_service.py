from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from content_sync.course_repository import (
    CohortSource,
    CourseRepositorySource,
    ModuleFlowSource,
    parse_course_repository,
)
from courses.models import (
    Answer,
    AnswerTypes,
    Cohort,
    Course,
    CourseCurriculumImportRun,
    CurriculumFlowItem,
    CurriculumFormat,
    Enrollment,
    Homework,
    HomeworkState,
    Module,
    Project,
    ProjectCriteriaAssignment,
    Question,
    QuestionTypes,
    ReviewCriteria,
    ReviewCriteriaTypes,
    Submission,
    Unit,
    User,
)
from courses.services.curriculum_import import (
    CurriculumImportCommand,
    CurriculumImportError,
    derived_cohort_description,
    import_course_repository_curriculum,
    is_derived_cohort_description,
)
from courses.services.curriculum_source import HomeworkSummarySource
from courses.tests.test_shared_curriculum_import import fixture_snapshot, make_command

FIXTURE_ROOT = (
    Path(__file__).parents[2]
    / "content_sync"
    / "tests"
    / "fixtures"
    / "course_repository"
    / "llm_zoomcamp_2026"
)
FIRST_COMMIT = "a" * 40
SECOND_COMMIT = "b" * 40
THIRD_COMMIT = "c" * 40
SOURCE_UUID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")


def fixture_source(
    *, commit_sha: str = FIRST_COMMIT, homework_opening: bytes | None = None
) -> CourseRepositorySource:
    snapshot = {
        path.relative_to(FIXTURE_ROOT).as_posix(): path.read_bytes()
        for path in FIXTURE_ROOT.rglob("*")
        if path.is_file()
    }
    if homework_opening is not None:
        manifest = "cohorts/2026/01-agentic-rag/homework.yaml"
        snapshot[manifest] = snapshot[manifest].replace(b"initial_state: open", homework_opening)
    return parse_course_repository(snapshot, commit_sha=commit_sha)


def source_without_site_description(*, commit_sha: str = FIRST_COMMIT) -> CourseRepositorySource:
    """Parse the fixture repository as if it published no ``SITE.md``."""

    snapshot = {
        path.relative_to(FIXTURE_ROOT).as_posix(): path.read_bytes()
        for path in FIXTURE_ROOT.rglob("*")
        if path.is_file()
    }
    del snapshot["SITE.md"]
    return parse_course_repository(snapshot, commit_sha=commit_sha)


def explicit_legacy_source() -> CourseRepositorySource:
    source = fixture_source()
    explicit_legacy = next(
        cohort
        for cohort in source.cohorts
        if cohort.format == "legacy" and not cohort.is_implicit_legacy
    )
    return replace(
        source,
        cohorts=(explicit_legacy,),
        modules=(),
        homeworks=(),
    )


def import_command(
    source: CourseRepositorySource,
    *,
    commit_sha: str = FIRST_COMMIT,
    source_uuid: UUID = SOURCE_UUID,
) -> CurriculumImportCommand:
    return CurriculumImportCommand(
        source=source,
        source_uuid=source_uuid,
        source_stable_id="llm-zoomcamp",
        repository_owner="DataTalksClub",
        repository_name="llm-zoomcamp",
        repository_branch="main",
        commit_sha=commit_sha,
    )


class CurriculumImportServiceTests(TestCase):
    def test_import_schedules_a_homework_created_closed(self):
        self.create_adoption_target()
        manifest = "cohorts/2026/01-agentic-rag/homework.yaml"
        opens_at = "2026-06-15T21:59:00Z"
        source = fixture_source(
            homework_opening=f"initial_state: closed\nopens_at: {opens_at}".encode()
        )
        import_course_repository_curriculum(import_command(source))

        homework = Homework.objects.get(source_path=manifest)
        self.assertEqual(homework.state, HomeworkState.CLOSED.value)
        self.assertEqual(homework.opens_at, datetime.fromisoformat(opens_at))

    def test_import_warns_about_closed_future_homework_without_an_opening_date(self):
        from unittest.mock import patch

        self.create_adoption_target()
        source = fixture_source(homework_opening=b"initial_state: closed")
        before_deadline = datetime.fromisoformat("2026-06-15T00:00:00Z")
        with (
            patch("django.utils.timezone.now", return_value=before_deadline),
            self.assertLogs("courses.services.curriculum_import", level="WARNING") as logs,
        ):
            import_course_repository_curriculum(import_command(source))

        self.assertIn(
            "Closed homework has a future deadline and no opening date", "\n".join(logs.output)
        )

    def create_adoption_target(self) -> tuple[Course, Cohort, Project]:
        course = Course.objects.create(
            slug="llm-zoomcamp",
            title="DB-managed LLM course",
        )
        cohort = Cohort.objects.create(
            course=course,
            slug="llm-zoomcamp-2026",
            identifier="2026",
            year=2026,
            title="DB-managed LLM cohort",
            description="Existing cohort",
            min_projects_to_pass=2,
            project_passing_score=7,
            registration_url="https://example.com/register",
        )
        now = timezone.now()
        project = Project.objects.create(
            course=cohort,
            slug="project-01",
            title="Existing capstone",
            submission_due_date=now + timedelta(days=30),
            peer_review_due_date=now + timedelta(days=37),
        )
        return course, cohort, project

    def import_fixture_with_project(self):
        course, cohort, project = self.create_adoption_target()
        result = import_course_repository_curriculum(import_command(fixture_source()))
        course.refresh_from_db()
        cohort.refresh_from_db()
        project.refresh_from_db()
        return result, course, cohort, project

    def test_adopts_the_course_description_the_repository_publishes_in_site_md(self):
        _, course, _, _ = self.import_fixture_with_project()

        self.assertEqual(
            course.description,
            "A free course about building production-style applications with language models.",
        )

    def test_assigns_the_cohort_description_the_manifest_states(self):
        """A stated description is the repository's own; it replaces the stored copy.

        This first-schema manifest carries the sentence itself.  The page then
        reads it as a placeholder by its shape, the same as the derived one.
        """

        _, _, cohort, _ = self.import_fixture_with_project()

        self.assertEqual(cohort.description, "The 2026 live delivery of LLM Zoomcamp.")
        self.assertTrue(is_derived_cohort_description(cohort.description))

    def test_keeps_the_stored_description_when_the_repository_publishes_no_site_md(self):
        """A repository with no ``SITE.md`` must not disturb curated catalogue copy.

        Assigning the parsed description unconditionally is what replaced three families'
        curated text with their README banners, so absence has to mean "leave it alone"
        rather than "blank it" or "fall back to the README".
        """

        curated = "Free nine-week course on production LLM systems."
        course, _, _ = self.create_adoption_target()
        course.description = curated
        course.save(update_fields=["description"])

        import_course_repository_curriculum(import_command(source_without_site_description()))

        course.refresh_from_db()
        self.assertEqual(course.description, curated)

    def test_project_summary_is_set_when_published_and_kept_when_omitted(self):
        _, course, _, _ = self.import_fixture_with_project()
        course.project_summary = "Curated summary kept by the database."
        course.save(update_fields=["project_summary"])

        # The fixture's course.yaml carries no project_summary: the stored copy stands.
        import_course_repository_curriculum(
            import_command(fixture_source(commit_sha=SECOND_COMMIT), commit_sha=SECOND_COMMIT)
        )
        course.refresh_from_db()
        self.assertEqual(course.project_summary, "Curated summary kept by the database.")

        published = fixture_source(commit_sha=THIRD_COMMIT)
        published = replace(
            published,
            course=replace(published.course, project_summary="Learners ship a RAG app."),
        )
        import_course_repository_curriculum(import_command(published, commit_sha=THIRD_COMMIT))
        course.refresh_from_db()
        self.assertEqual(course.project_summary, "Learners ship a RAG app.")

    def test_reimport_preserves_the_database_managed_starting_point(self):
        _, course, _, _ = self.import_fixture_with_project()
        course.starting_point = "You have a question to answer with your own documents."
        course.save(update_fields=["starting_point"])

        import_course_repository_curriculum(
            import_command(
                fixture_source(commit_sha=SECOND_COMMIT),
                commit_sha=SECOND_COMMIT,
            )
        )

        course.refresh_from_db()
        self.assertEqual(
            course.starting_point,
            "You have a question to answer with your own documents.",
        )

    def test_schema_one_import_preserves_stored_prerequisites(self):
        _, course, _, _ = self.import_fixture_with_project()
        course.prerequisites = "Know Python and the command line."
        course.save(update_fields=["prerequisites"])

        import_course_repository_curriculum(
            import_command(
                fixture_source(commit_sha=SECOND_COMMIT),
                commit_sha=SECOND_COMMIT,
            )
        )

        course.refresh_from_db()
        self.assertEqual(course.prerequisites, "Know Python and the command line.")

    def test_creates_new_course_and_explicit_cohort_from_source_metadata(self):
        result = import_course_repository_curriculum(import_command(explicit_legacy_source()))

        self.assertFalse(result.replayed)
        self.assertEqual(result.course.slug, "llm-zoomcamp")
        self.assertEqual(result.course.source_stable_id, "llm-zoomcamp")
        self.assertEqual(result.course.source_content_id, "11111111-1111-4111-8111-111111111111")
        cohort = Cohort.objects.get(course=result.course)
        self.assertEqual(cohort.identifier, "2025")
        self.assertEqual(cohort.curriculum_format, CurriculumFormat.LEGACY)
        self.assertTrue(cohort.visible)
        self.assertEqual(cohort.source_path, "cohorts/2025/cohort.yaml")
        self.assertEqual(result.counts["cohorts"], 1)
        self.assertEqual(result.run.state, CourseCurriculumImportRun.State.SUCCEEDED)
        self.assertRegex(result.run.manifest_checksum or "", r"^[0-9a-f]{64}$")

    def test_explicit_legacy_metadata_does_not_import_or_replace_curriculum(self):
        course = Course.objects.create(slug="llm-zoomcamp", title="Existing")
        cohort = Cohort.objects.create(
            course=course,
            slug="llm-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="Existing 2025",
            description="Existing",
        )
        homework = Homework.objects.create(
            course=cohort,
            slug="legacy-homework",
            title="Legacy homework",
            due_date=timezone.now() + timedelta(days=7),
        )
        project = Project.objects.create(
            course=cohort,
            slug="legacy-project",
            title="Legacy project",
            submission_due_date=timezone.now() + timedelta(days=8),
            peer_review_due_date=timezone.now() + timedelta(days=9),
        )

        result = import_course_repository_curriculum(import_command(explicit_legacy_source()))

        cohort.refresh_from_db()
        self.assertEqual(cohort.curriculum_format, CurriculumFormat.LEGACY)
        self.assertEqual(cohort.title, "LLM Zoomcamp 2025")
        self.assertTrue(Homework.objects.filter(pk=homework.pk).exists())
        self.assertTrue(Project.objects.filter(pk=project.pk).exists())
        self.assertEqual(Module.objects.filter(cohort=cohort).count(), 0)
        self.assertEqual(result.counts["homeworks"], 0)

    def test_repository_summary_updates_matching_legacy_homework_without_erasing_it(self):
        course = Course.objects.create(slug="llm-zoomcamp", title="Existing")
        cohort = Cohort.objects.create(
            course=course,
            slug="llm-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="Existing 2025",
        )
        homework = Homework.objects.create(
            course=cohort,
            slug="legacy-homework",
            title="Legacy homework",
            description="Older summary.",
            due_date=timezone.now() + timedelta(days=7),
        )
        source = explicit_legacy_source()
        source = replace(
            source,
            course=replace(
                source.course,
                homework_summaries=(
                    HomeworkSummarySource(
                        slug="legacy-homework",
                        summary="Explore the source data and validate its quality.",
                    ),
                ),
            ),
        )

        import_course_repository_curriculum(import_command(source))
        homework.refresh_from_db()
        self.assertEqual(
            homework.description,
            "Explore the source data and validate its quality.",
        )

        source_without_summaries = replace(
            explicit_legacy_source(),
            commit_sha=SECOND_COMMIT,
            course=replace(explicit_legacy_source().course, homework_summaries=()),
        )
        import_course_repository_curriculum(
            import_command(
                source_without_summaries,
                commit_sha=SECOND_COMMIT,
            )
        )
        homework.refresh_from_db()
        self.assertEqual(
            homework.description,
            "Explore the source data and validate its quality.",
        )

    def test_llm_fixture_materializes_modules_units_homework_and_questions(self):
        result, course, cohort, project = self.import_fixture_with_project()

        self.assertEqual(Cohort.objects.filter(course=course).count(), 2)
        self.assertFalse(Cohort.objects.filter(course=course, identifier="2024").exists())
        self.assertEqual(cohort.curriculum_format, CurriculumFormat.MODULES)
        module = Module.objects.get(cohort=cohort)
        self.assertEqual(module.terminal_homework.slug, "hw1")
        self.assertEqual(module.source_content_id, "21111111-1111-4111-8111-111111111111")
        units = list(Unit.objects.filter(module=module))
        self.assertEqual([unit.slug for unit in units], ["01-intro", "02-environment"])
        self.assertIn("The first lesson in the Agentic RAG", units[0].content_markdown)
        self.assertIn("<", units[0].rendered_html)
        # The lesson frontmatter never reaches ``content_markdown``, so the
        # projection is the only place its video and code files survive.
        self.assertEqual(units[0].video_url, "https://www.youtube.com/watch?v=fixture-intro")
        self.assertEqual(
            units[0].code_sources,
            [
                {
                    "label": "notebook.ipynb",
                    "source_path": "cohorts/2026/01-agentic-rag/code/notebook.ipynb",
                }
            ],
        )
        self.assertEqual(units[1].video_url, "")
        self.assertEqual(units[1].code_sources, [])

        homework = module.terminal_homework
        self.assertIn("working through every unit", homework.instructions_markdown)
        # The instructions path is the only bridge from a lesson's
        # ``homework.md`` link to the page that publishes them.
        self.assertEqual(
            homework.instructions_source_path,
            "cohorts/2026/01-agentic-rag/homework.md",
        )
        self.assertEqual(homework.state, HomeworkState.OPEN.value)
        questions = list(Question.objects.filter(homework=homework).order_by("pk"))
        self.assertEqual(
            [question.question_type for question in questions],
            [QuestionTypes.MULTIPLE_CHOICE.value, QuestionTypes.FREE_FORM_LONG.value],
        )
        self.assertEqual(questions[0].source_option_ids, ["pages-24", "pages-72"])
        self.assertEqual(questions[0].possible_answers, "24\n72")
        self.assertIsNotNone(questions[0].answer_envelope)
        self.assertIsNone(questions[0].correct_answer)
        self.assertEqual(questions[1].answer_type, AnswerTypes.ANY.value)
        self.assertIsNone(questions[1].answer_envelope)
        self.assertTrue(Project.objects.filter(pk=project.pk).exists())
        self.assertEqual(result.counts["modules"], 1)
        self.assertEqual(result.counts["units"], 2)
        self.assertEqual(result.counts["questions"], 2)

    def test_legacy_numeric_homework_specs_import_as_any_with_answers_preserved(self):
        _, cohort, _ = self.create_adoption_target()
        snapshot = {
            path.relative_to(FIXTURE_ROOT).as_posix(): path.read_bytes()
            for path in FIXTURE_ROOT.rglob("*")
            if path.is_file()
        }
        path = "cohorts/2026/01-agentic-rag/homework.yaml"
        manifest = snapshot[path].replace(b"type: multiple_choice", b"type: free_form")
        options_start = manifest.index(b"    options:\n")
        points_start = manifest.index(b"    points: 1", options_start)
        question_pk = None
        for points, answer_type in enumerate(("FLT", "INT", "float", "integer"), start=1):
            with self.subTest(answer_type=answer_type):
                snapshot[path] = (
                    manifest[:options_start]
                    + f"    answer_type: {answer_type}\n".encode()
                    + manifest[points_start:].replace(b"points: 1", f"points: {points}".encode(), 1)
                )
                commit = f"{points:040x}"
                source = parse_course_repository(snapshot, commit_sha=commit)
                answer_envelope = source.homeworks[0].questions[0].answer
                self.assertIsNotNone(answer_envelope)

                import_course_repository_curriculum(import_command(source, commit_sha=commit))

                question = Question.objects.get(
                    homework__course=cohort, source_question_id="lesson-page-count"
                )
                self.assertEqual(question.answer_type, AnswerTypes.ANY.value)
                self.assertEqual(question.answer_envelope, dict(answer_envelope or {}))
                self.assertEqual(question.scores_for_correct_answer, points)
                if question_pk is None:
                    question_pk = question.pk
                    Question.objects.filter(pk=question.pk).update(correct_answer="0.81")
                else:
                    self.assertEqual(question.pk, question_pk)
                    self.assertEqual(question.correct_answer, "0.81")

    def test_shared_module_source_is_isolated_per_cohort_and_upserts_by_source_id(self):
        _course, cohort_2026, _project = self.create_adoption_target()
        source = fixture_source()
        modules_cohort = next(cohort for cohort in source.cohorts if cohort.format == "modules")
        module_flow = next(
            item for item in modules_cohort.flow if isinstance(item, ModuleFlowSource)
        )
        second_homework = replace(
            module_flow.homework,
            content_id="53333333-3333-4333-8333-333333333333",
            source_path="cohorts/spring-2027/01-agentic-rag/homework.yaml",
            due_at=module_flow.homework.due_at + timedelta(days=365),
        )
        second_cohort = replace(
            modules_cohort,
            content_id="43333333-3333-4333-8333-333333333333",
            source_path="cohorts/spring-2027/cohort.yaml",
            identifier="spring-2027",
            legacy_slug="llm-zoomcamp-spring-2027",
            year=2027,
            title="LLM Zoomcamp Spring 2027",
            start_date=modules_cohort.start_date + timedelta(days=365),
            end_date=modules_cohort.end_date + timedelta(days=365),
            flow=(ModuleFlowSource(module=module_flow.module, homework=second_homework),),
        )
        source = replace(
            source,
            cohorts=(modules_cohort, second_cohort),
            homeworks=(module_flow.homework, second_homework),
        )

        first = import_course_repository_curriculum(import_command(source))
        cohort_2027 = Cohort.objects.get(course=first.course, identifier="spring-2027")
        modules = list(
            Module.objects.filter(cohort__in=(cohort_2026, cohort_2027)).order_by("cohort_id")
        )
        self.assertEqual(len(modules), 2)
        self.assertEqual(modules[0].source_content_id, modules[1].source_content_id)
        original_module_pks = {module.cohort_id: module.pk for module in modules}
        original_unit_pks = {
            unit.module.cohort_id: unit.pk
            for unit in Unit.objects.filter(slug="01-intro").select_related("module")
        }

        updated_unit = replace(
            module_flow.module.units[0],
            title="Updated shared introduction",
            markdown="# Updated shared introduction\n",
        )
        updated_module = replace(
            module_flow.module,
            units=(updated_unit, *module_flow.module.units[1:]),
        )
        updated_cohorts: list[CohortSource] = []
        for cohort_source in source.cohorts:
            flow = tuple(
                ModuleFlowSource(module=updated_module, homework=item.homework)
                if isinstance(item, ModuleFlowSource)
                else item
                for item in cohort_source.flow
            )
            updated_cohorts.append(replace(cohort_source, flow=flow))
        updated_source = replace(
            source,
            commit_sha=SECOND_COMMIT,
            cohorts=tuple(updated_cohorts),
            modules=(updated_module,),
        )

        import_course_repository_curriculum(
            import_command(updated_source, commit_sha=SECOND_COMMIT)
        )

        for module in Module.objects.filter(cohort__in=(cohort_2026, cohort_2027)):
            self.assertEqual(module.pk, original_module_pks[module.cohort_id])
            unit = module.units.get(slug="01-intro")
            self.assertEqual(unit.pk, original_unit_pks[module.cohort_id])
            self.assertEqual(unit.title, "Updated shared introduction")

    def test_exact_source_commit_and_parser_replay_is_a_no_op(self):
        source = explicit_legacy_source()
        first = import_course_repository_curriculum(import_command(source))
        course_pk = first.course.pk
        cohort_pk = first.cohorts[0].pk

        second = import_course_repository_curriculum(import_command(source))

        self.assertTrue(second.replayed)
        self.assertEqual(second.run.pk, first.run.pk)
        self.assertEqual(second.course.pk, course_pk)
        self.assertEqual(second.cohorts[0].pk, cohort_pk)
        self.assertEqual(CourseCurriculumImportRun.objects.count(), 1)
        self.assertEqual(Course.objects.count(), 1)
        self.assertEqual(Cohort.objects.count(), 1)

    def test_project_is_placed_in_exact_source_flow_order(self):
        _result, _course, cohort, project = self.import_fixture_with_project()

        flow = list(CurriculumFlowItem.objects.filter(cohort=cohort))
        self.assertEqual([item.position for item in flow], [0, 1])
        self.assertIsNotNone(flow[0].module_id)
        self.assertEqual(flow[1].project_id, project.pk)
        self.assertEqual(Project.objects.filter(course=cohort).count(), 1)

    def test_missing_project_rejects_atomically_with_redacted_diagnostic(self):
        with self.assertRaises(CurriculumImportError) as raised:
            import_course_repository_curriculum(import_command(fixture_source()))

        self.assertEqual(raised.exception.code, "project_reference_missing")
        self.assertFalse(Course.objects.filter(slug="llm-zoomcamp").exists())
        self.assertEqual(Cohort.objects.count(), 0)
        run = CourseCurriculumImportRun.objects.get()
        self.assertEqual(run.state, CourseCurriculumImportRun.State.REJECTED)
        self.assertEqual(
            run.diagnostics,
            [
                {
                    "code": "project_reference_missing",
                    "source_path": "cohorts/2026/cohort.yaml",
                    "pointer": "/flow/1/project",
                }
            ],
        )
        self.assertNotIn("project-01", str(run.diagnostics))

    def test_import_preserves_db_owned_cohort_homework_project_and_criteria_fields(self):
        _result, _course, cohort, project = self.import_fixture_with_project()
        criterion = ReviewCriteria.objects.create(
            course=cohort,
            description="Keep this criterion",
            options=[{"criteria": "Good", "score": 1}],
            review_criteria_type=ReviewCriteriaTypes.RADIO_BUTTONS.value,
        )
        assignment = ProjectCriteriaAssignment.objects.create(
            project=project,
            criteria=criterion,
            position=0,
        )
        homework = Homework.objects.get(course=cohort, slug="hw1")
        homework.state = HomeworkState.SCORED.value
        homework.description = "Operator-owned note"
        homework.instructions_url = "https://example.com/operator-instructions"
        homework.save()
        cohort.finished = True
        cohort.first_homework_scored = True
        cohort.min_projects_to_pass = 2
        cohort.project_passing_score = 7
        cohort.save()
        project.state = "PR"
        project.title = "Operator-owned project title"
        project.save()

        changed_source = fixture_source(commit_sha=SECOND_COMMIT)
        changed_source = replace(
            changed_source,
            course=replace(changed_source.course, title="Updated source title"),
        )
        import_course_repository_curriculum(
            import_command(changed_source, commit_sha=SECOND_COMMIT)
        )

        cohort.refresh_from_db()
        homework.refresh_from_db()
        project.refresh_from_db()
        self.assertTrue(cohort.finished)
        self.assertTrue(cohort.first_homework_scored)
        self.assertEqual(cohort.min_projects_to_pass, 2)
        self.assertEqual(cohort.project_passing_score, 7)
        self.assertEqual(homework.state, HomeworkState.SCORED.value)
        self.assertEqual(homework.description, "Operator-owned note")
        self.assertEqual(homework.instructions_url, "https://example.com/operator-instructions")
        self.assertEqual(project.title, "Operator-owned project title")
        self.assertEqual(project.state, "PR")
        self.assertTrue(ProjectCriteriaAssignment.objects.filter(pk=assignment.pk).exists())
        self.assertTrue(ReviewCriteria.objects.filter(pk=criterion.pk).exists())

    def _submit(self, cohort, homework, question, *, username="learner"):
        user = User.objects.create_user(username=username)
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        submission = Submission.objects.create(
            homework=homework, student=user, enrollment=enrollment
        )
        return Answer.objects.create(submission=submission, question=question, answer_text="x")

    def test_adopts_the_cmp_question_learners_answered_instead_of_duplicating_it(self):
        """The CMP import may have created the row learners answered.

        Creating the repository question beside it left the answers on a question the
        repository does not know and showed the question twice; an exact definition
        match is the same question, so it takes the repository identity instead.
        """

        _result, _course, cohort, _project = self.import_fixture_with_project()
        homework = Homework.objects.get(course=cohort, slug="hw1")
        Question.objects.get(homework=homework, source_question_id="reflection").delete()
        cmp_row = Question.objects.create(
            homework=homework,
            text="What did you learn from this module?",
            question_type=QuestionTypes.FREE_FORM_LONG.value,
            answer_type=AnswerTypes.ANY.value,
            possible_answers="",
            scores_for_correct_answer=0,
        )
        answer = self._submit(cohort, homework, cmp_row)

        import_course_repository_curriculum(
            import_command(fixture_source(commit_sha=SECOND_COMMIT), commit_sha=SECOND_COMMIT)
        )

        cmp_row.refresh_from_db()
        answer.refresh_from_db()
        self.assertEqual(cmp_row.source_question_id, "reflection")
        self.assertEqual(str(cmp_row.source_content_id), "62222222-2222-4222-8222-222222222222")
        self.assertEqual(answer.question_id, cmp_row.pk)
        self.assertEqual(
            Question.objects.filter(
                homework=homework, text="What did you learn from this module?"
            ).count(),
            1,
        )

    def test_a_cmp_question_with_another_definition_is_not_adopted(self):
        _result, _course, cohort, _project = self.import_fixture_with_project()
        homework = Homework.objects.get(course=cohort, slug="hw1")
        Question.objects.get(homework=homework, source_question_id="reflection").delete()
        cmp_row = Question.objects.create(
            homework=homework,
            text="What did you learn from this module?",
            question_type=QuestionTypes.FREE_FORM.value,
            answer_type=AnswerTypes.ANY.value,
            scores_for_correct_answer=0,
        )
        self._submit(cohort, homework, cmp_row)

        import_course_repository_curriculum(
            import_command(fixture_source(commit_sha=SECOND_COMMIT), commit_sha=SECOND_COMMIT)
        )

        cmp_row.refresh_from_db()
        self.assertIsNone(cmp_row.source_content_id)
        self.assertTrue(
            Question.objects.filter(homework=homework, source_question_id="reflection").exists()
        )

    def test_a_scored_homework_gets_no_new_questions_from_the_repository(self):
        """A question added after scoring could never be answered (intake 920284be).

        LLM Zoomcamp 2026 homework-01..05 were scored with six questions each; a later
        repository pull appended two source questions with an undeployed answer key, and
        the public stats page answered 500 for them.
        """

        _result, _course, cohort, _project = self.import_fixture_with_project()
        homework = Homework.objects.get(course=cohort, slug="hw1")
        Question.objects.get(homework=homework, source_question_id="reflection").delete()
        Homework.objects.filter(pk=homework.pk).update(state=HomeworkState.SCORED.value)

        with self.assertLogs("courses.services.curriculum_import", "WARNING") as logs:
            import_course_repository_curriculum(
                import_command(fixture_source(commit_sha=SECOND_COMMIT), commit_sha=SECOND_COMMIT)
            )

        self.assertFalse(
            Question.objects.filter(homework=homework, source_question_id="reflection").exists()
        )
        self.assertTrue(
            Question.objects.filter(
                homework=homework, source_question_id="lesson-page-count"
            ).exists()
        )
        skipped = [
            r for r in logs.records if r.getMessage() == "curriculum_question_addition_skipped"
        ]
        self.assertEqual([r.source_question_id for r in skipped], ["reflection"])
        self.assertEqual(skipped[0].homework_id, homework.pk)

    def test_an_empty_option_list_matches_no_options_on_a_submitted_homework(self):
        """CMP writes "no options" as an empty string; the repository writes NULL."""

        _result, _course, cohort, _project = self.import_fixture_with_project()
        homework = Homework.objects.get(course=cohort, slug="hw1")
        question = Question.objects.get(homework=homework, source_question_id="reflection")
        Question.objects.filter(pk=question.pk).update(possible_answers="")
        self._submit(cohort, homework, question)

        import_course_repository_curriculum(
            import_command(fixture_source(commit_sha=SECOND_COMMIT), commit_sha=SECOND_COMMIT)
        )

        question.refresh_from_db()
        self.assertIsNone(question.possible_answers)

    def test_history_breaking_question_change_rolls_back_all_source_updates(self):
        _result, course, cohort, _project = self.import_fixture_with_project()
        homework = Homework.objects.get(course=cohort, slug="hw1")
        question = Question.objects.get(homework=homework, source_question_id="lesson-page-count")
        user = User.objects.create_user(username="learner")
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        submission = Submission.objects.create(
            homework=homework,
            student=user,
            enrollment=enrollment,
        )
        Answer.objects.create(submission=submission, question=question, answer_text="1")

        source = fixture_source(commit_sha=SECOND_COMMIT)
        modules_cohort = next(item for item in source.cohorts if item.format == "modules")
        module_flow = next(
            item for item in modules_cohort.flow if isinstance(item, ModuleFlowSource)
        )
        changed_question = replace(module_flow.homework.questions[0], points=99)
        changed_homework = replace(
            module_flow.homework,
            questions=(changed_question, *module_flow.homework.questions[1:]),
        )
        changed_flow = tuple(
            ModuleFlowSource(module=item.module, homework=changed_homework)
            if isinstance(item, ModuleFlowSource)
            else item
            for item in modules_cohort.flow
        )
        changed_cohort = replace(modules_cohort, flow=changed_flow)
        changed_source = replace(
            source,
            course=replace(source.course, title="Must roll back"),
            cohorts=tuple(
                changed_cohort if item.content_id == changed_cohort.content_id else item
                for item in source.cohorts
            ),
            homeworks=(changed_homework,),
        )

        with self.assertRaises(CurriculumImportError) as raised:
            import_course_repository_curriculum(
                import_command(changed_source, commit_sha=SECOND_COMMIT)
            )

        self.assertEqual(raised.exception.code, "protected_question_change")
        course.refresh_from_db()
        question.refresh_from_db()
        self.assertEqual(course.title, "LLM Zoomcamp")
        self.assertEqual(question.scores_for_correct_answer, 1)
        rejected = CourseCurriculumImportRun.objects.get(commit_sha=SECOND_COMMIT)
        self.assertEqual(rejected.state, CourseCurriculumImportRun.State.REJECTED)


class DerivedCohortDescriptionTests(SimpleTestCase):
    """The placeholder the schema-2 importer stores in the required ``Cohort.description``."""

    def test_live_and_self_paced_cohorts_get_their_own_wording(self):
        self.assertEqual(
            derived_cohort_description(
                course_title="Data Engineering Zoomcamp", identifier="2027", self_paced=False
            ),
            "Data Engineering Zoomcamp 2027 cohort.",
        )
        self.assertEqual(
            derived_cohort_description(
                course_title="Data Engineering Zoomcamp", identifier="self-paced", self_paced=True
            ),
            "Data Engineering Zoomcamp self-paced edition.",
        )

    def test_every_generated_description_is_recognised(self):
        for course_title in (
            "Data Engineering Zoomcamp",
            "C++ (advanced)",
            "LLM Zoomcamp.",
            "Machine Learning Zoomcamp [2027]",
            "dlt + dbt: pipelines*",
            "Data Engineering\nZoomcamp",
        ):
            for identifier, self_paced in (
                ("2027", False),
                ("spring-2027", False),
                ("self-paced", True),
            ):
                with self.subTest(course_title=course_title, identifier=identifier):
                    description = derived_cohort_description(
                        course_title=course_title, identifier=identifier, self_paced=self_paced
                    )

                    self.assertTrue(is_derived_cohort_description(description))

    def test_the_wording_earlier_imports_stored_is_still_recognised(self):
        for description in (
            "The 2027 live delivery of Data Engineering Zoomcamp.",
            "The self-paced delivery of Data Engineering Zoomcamp.",
            "The 2027 live delivery of C++ (advanced).",
            "The self-paced delivery of C++ (advanced).",
        ):
            with self.subTest(description=description):
                self.assertTrue(is_derived_cohort_description(description))

    def test_an_authored_description_is_not_recognised(self):
        for description in (
            "Free nine-week course on production LLM systems.",
            "Existing cohort",
            "The 2025 delivery of LLM Zoomcamp.",
            # The placeholder's shape with an author's copy around it is not the placeholder.
            "The 2027 live delivery of Data Engineering Zoomcamp. Registration is open.",
            "About the 2027 live delivery of Data Engineering Zoomcamp.",
        ):
            with self.subTest(description=description):
                self.assertFalse(is_derived_cohort_description(description))


class ImportedCohortDescriptionTests(TestCase):
    """What the schema-2 import stores in a cohort's required ``description``."""

    def test_every_delivery_gets_a_derived_description(self):
        import_course_repository_curriculum(make_command(fixture_snapshot()))

        self.assertEqual(
            Cohort.objects.get(identifier="2026").description,
            "LLM Zoomcamp 2026 cohort.",
        )
        for identifier in ("2026", "self-paced", "2025"):
            with self.subTest(identifier=identifier):
                description = Cohort.objects.get(identifier=identifier).description

                self.assertTrue(is_derived_cohort_description(description))

    def test_a_reimport_leaves_the_stored_description_alone(self):
        """A manifest that states no description has no opinion on the stored copy.

        Assigning the absent value is what replaced every curated cohort
        description with the placeholder on each import, the way the family's
        curated text was once replaced (``CurriculumImportServiceTests``).
        """

        family = Course.objects.create(slug="llm-zoomcamp", title="LLM Zoomcamp")
        authored = Cohort.objects.create(
            course=family,
            slug="llm-zoomcamp-2026",
            identifier="2026",
            year=2026,
            title="LLM Zoomcamp 2026",
            description="The authored cohort description.",
        )
        # The wording earlier imports stored stays as it is, and still reads as derived.
        placeholder = Cohort.objects.create(
            course=family,
            slug="llm-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="LLM Zoomcamp 2025",
            description="The 2025 live delivery of LLM Zoomcamp.",
        )

        import_course_repository_curriculum(make_command(fixture_snapshot()))

        authored.refresh_from_db()
        placeholder.refresh_from_db()
        self.assertEqual(authored.description, "The authored cohort description.")
        self.assertEqual(placeholder.description, "The 2025 live delivery of LLM Zoomcamp.")
        self.assertTrue(is_derived_cohort_description(placeholder.description))
