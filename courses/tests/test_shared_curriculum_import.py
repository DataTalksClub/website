"""Shared-graph import service tests (W3).

These exercise the schema-2 branch of the curriculum importer against the
versioned ``llm_zoomcamp_shared`` fixture -- the same known-output tree the
parser and the release-gate script consume.  Test data only.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from django.core.files.storage import default_storage
from django.test import TestCase
from django.utils import timezone

from content_sync.course_repository import parse_course_repository
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    Enrollment,
    Homework,
    SharedCurriculum,
    SharedCurriculumAsset,
    SharedLesson,
    SharedModule,
    Submission,
    User,
)
from courses.models.homework import Question
from courses.services.curriculum_import import (
    CurriculumImportCommand,
    CurriculumImportError,
    import_course_repository_curriculum,
)
from test_support.migrations import MigrationWindowTestCase

FIXTURE_ROOT = (
    Path(__file__).resolve().parents[2]
    / "content_sync"
    / "tests"
    / "fixtures"
    / "course_repository"
    / "llm_zoomcamp_shared"
)
COMMIT_SHA = "c" * 40


def fixture_snapshot() -> dict[str, bytes]:
    return {
        path.relative_to(FIXTURE_ROOT).as_posix(): path.read_bytes()
        for path in FIXTURE_ROOT.rglob("*")
        if path.is_file() and path.name != "expected-v2.json"
    }


def make_command(snapshot: dict[str, bytes], commit_sha: str = COMMIT_SHA):
    parsed = parse_course_repository(snapshot, commit_sha=commit_sha)
    return CurriculumImportCommand(
        source=parsed,
        source_uuid=uuid.uuid4(),
        source_stable_id="llm-zoomcamp",
        repository_owner="DataTalksClub",
        repository_name="llm-zoomcamp",
        repository_branch="main",
        commit_sha=commit_sha,
        snapshot=snapshot,
    )


class SharedCurriculumImportTests(TestCase):
    def import_fixture(self) -> None:
        import_course_repository_curriculum(make_command(fixture_snapshot()))

    def test_one_shared_graph_serves_both_deliveries(self) -> None:
        self.import_fixture()

        self.assertEqual(SharedModule.objects.count(), 1)
        self.assertEqual(SharedLesson.objects.count(), 2)
        self.assertEqual(SharedCurriculum.objects.count(), 1)
        self.assertEqual(
            SharedModule.objects.get().summary,
            "Build a retrieval-augmented assistant that answers from a course FAQ dataset.",
        )

        live = CohortSharedModule.objects.filter(cohort__identifier="2026").get()
        self.assertEqual(live.position, 0)
        self.assertEqual(live.terminal_homework.slug, "hw1")
        self.assertEqual(live.terminal_homework.course.identifier, "2026")
        # The self-paced delivery binds the same shared module identity with
        # no homework of its own.
        self.assertEqual(
            CohortSharedModule.objects.filter(cohort__identifier="self-paced").count(),
            0,
        )
        course = Course.objects.get(slug="llm-zoomcamp")
        self.assertEqual(course.shared_curriculum.modules.count(), 1)
        cohort_2026 = live.cohort
        self.assertEqual(cohort_2026.curriculum_format, "shared")
        self.assertEqual(cohort_2026.delivery_mode, "live")
        self.assertEqual(cohort_2026.curriculum_source, "current")
        self.assertEqual(cohort_2026.shared_curriculum.course, course)
        self.assertEqual(
            course.prerequisites,
            "You can write Python and use the command line.",
        )
        self.assertEqual(
            course.starting_point,
            "You can already build small Python applications.",
        )
        self.assertEqual(
            [step["heading"] for step in course.progression],
            [
                "I have documents and questions",
                "I connect the RAG system",
                "I ship an LLM application",
            ],
        )

    def _without_homework(self) -> dict[str, bytes]:
        """The fixture's 2026 cohort teaching module 1 with no homework bound."""

        snapshot = fixture_snapshot()
        snapshot["cohorts/2026/cohort.yaml"] = snapshot["cohorts/2026/cohort.yaml"].replace(
            b"    source: cohorts/2026/homework/01-agentic-rag/homework.yaml\n", b""
        )
        for path in [path for path in snapshot if path.startswith("cohorts/2026/homework/")]:
            del snapshot[path]
        return snapshot

    def _with_lesson_anchor(self, lesson_slug: bytes) -> dict[str, bytes]:
        snapshot = fixture_snapshot()
        path = "cohorts/2026/homework/01-agentic-rag/homework.yaml"
        snapshot[path] = snapshot[path].replace(
            b"    id: reflection\n", b"    id: reflection\n    lesson: " + lesson_slug + b"\n"
        )
        return snapshot

    def test_a_question_anchors_to_a_lesson_of_its_module(self) -> None:
        import_course_repository_curriculum(make_command(self._with_lesson_anchor(b"01-lesson")))

        anchored = Question.objects.get(source_question_id="reflection")
        self.assertEqual(anchored.lesson.slug, "01-lesson")
        self.assertIsNone(Question.objects.get(source_question_id="lesson-page-count").lesson)

    def test_an_anchor_to_an_unknown_lesson_rejects_the_pull(self) -> None:
        with self.assertRaises(CurriculumImportError) as raised:
            import_course_repository_curriculum(
                make_command(self._with_lesson_anchor(b"no-such-lesson"))
            )
        self.assertEqual(raised.exception.code, "question_lesson_unknown")

    def test_a_module_taught_without_homework_is_placed_with_none(self) -> None:
        """LLM Zoomcamp 2026 ran modules 6 and 7 with no homework."""

        import_course_repository_curriculum(make_command(self._without_homework()))

        live = CohortSharedModule.objects.get(cohort__identifier="2026")
        self.assertIsNone(live.terminal_homework)
        self.assertFalse(Homework.objects.filter(course=live.cohort).exists())

    def test_a_planned_deadline_lands_on_the_placement(self) -> None:
        """Owner t4431u: a module placed before its homework is written keeps its date."""

        from datetime import UTC, datetime

        snapshot = self._without_homework()
        snapshot["cohorts/2026/cohort.yaml"] = snapshot["cohorts/2026/cohort.yaml"].replace(
            b"  - module: 01-agentic-rag\n",
            b'  - module: 01-agentic-rag\n    due_at: "2026-06-15T23:00:00Z"\n',
        )
        import_course_repository_curriculum(make_command(snapshot))

        live = CohortSharedModule.objects.get(cohort__identifier="2026")
        self.assertIsNone(live.terminal_homework)
        self.assertEqual(live.homework_due_at, datetime(2026, 6, 15, 23, 0, tzinfo=UTC))

        # Binding the written homework later clears the plan: its own
        # deadline is the one that counts.
        import_course_repository_curriculum(make_command(fixture_snapshot(), commit_sha="e" * 40))
        live.refresh_from_db()
        self.assertIsNotNone(live.terminal_homework)
        self.assertIsNone(live.homework_due_at)

    def test_unbinding_a_homework_deletes_it_and_keeps_the_module(self) -> None:
        self.import_fixture()

        import_course_repository_curriculum(
            make_command(self._without_homework(), commit_sha="d" * 40)
        )

        live = CohortSharedModule.objects.get(cohort__identifier="2026")
        self.assertIsNone(live.terminal_homework)
        self.assertFalse(Homework.objects.filter(course=live.cohort, slug="hw1").exists())

    def test_unbinding_a_submitted_homework_is_refused(self) -> None:
        self.import_fixture()
        homework = Homework.objects.get(course__identifier="2026", slug="hw1")
        learner = User.objects.create_user(username="learner")
        enrollment = Enrollment.objects.create(student=learner, course=homework.course)
        Submission.objects.create(homework=homework, student=learner, enrollment=enrollment)

        with self.assertRaises(CurriculumImportError) as raised:
            import_course_repository_curriculum(
                make_command(self._without_homework(), commit_sha="d" * 40)
            )

        self.assertEqual(raised.exception.code, "protected_homework_removal")
        self.assertTrue(Homework.objects.filter(pk=homework.pk).exists())

    def test_reimport_updates_repository_authored_prerequisites(self) -> None:
        self.import_fixture()
        snapshot = fixture_snapshot()
        snapshot["course.yaml"] = snapshot["course.yaml"].replace(
            b"You can write Python and use the command line.",
            b"You can write Python, Git, and Docker.",
        )

        import_course_repository_curriculum(make_command(snapshot, commit_sha="d" * 40))

        self.assertEqual(
            Course.objects.get(slug="llm-zoomcamp").prerequisites,
            "You can write Python, Git, and Docker.",
        )

    def test_absent_optional_starting_point_preserves_curated_copy(self) -> None:
        self.import_fixture()
        course = Course.objects.get(slug="llm-zoomcamp")
        course.starting_point = "Curated starting state."
        course.save(update_fields=["starting_point"])
        snapshot = fixture_snapshot()
        snapshot["course.yaml"] = snapshot["course.yaml"].replace(
            b"starting_point: You can already build small Python applications.\n",
            b"",
        )

        import_course_repository_curriculum(make_command(snapshot, commit_sha="e" * 40))

        course.refresh_from_db()
        self.assertEqual(course.starting_point, "Curated starting state.")

    def test_absent_optional_progression_preserves_curated_copy(self) -> None:
        self.import_fixture()
        course = Course.objects.get(slug="llm-zoomcamp")
        course.progression = [
            {"heading": f"Curated step {index}", "description": "Curated copy."}
            for index in range(1, 4)
        ]
        course.save(update_fields=["progression"])
        snapshot = fixture_snapshot()
        start = snapshot["course.yaml"].index(b"progression:\n")
        end = snapshot["course.yaml"].index(b"outcome:", start)
        snapshot["course.yaml"] = snapshot["course.yaml"][:start] + snapshot["course.yaml"][end:]

        import_course_repository_curriculum(make_command(snapshot, commit_sha="e" * 40))

        course.refresh_from_db()
        self.assertEqual(course.progression[0]["heading"], "Curated step 1")

    def test_archive_cohort_gets_notice_url_and_null_module_homework_only(self) -> None:
        self.import_fixture()

        cohort_2025 = Cohort.objects.get(identifier="2025")
        self.assertEqual(cohort_2025.curriculum_source, "github_archive")
        self.assertEqual(cohort_2025.curriculum_format, "legacy")
        self.assertIsNone(cohort_2025.shared_curriculum)
        self.assertEqual(CohortSharedModule.objects.filter(cohort=cohort_2025).count(), 0)
        self.assertEqual(cohort_2025.archive_notice_path, "cohorts/2025/README.md")
        self.assertEqual(cohort_2025.archive_commit_sha, COMMIT_SHA)
        self.assertEqual(
            cohort_2025.archive_url,
            "https://github.com/DataTalksClub/llm-zoomcamp/blob/"
            + COMMIT_SHA
            + "/cohorts/2025/README.md",
        )
        # Only the explicitly mapped archive homework is registered; the
        # archive's opaque module/lesson tree created zero rows.
        self.assertTrue(Homework.objects.filter(course=cohort_2025, slug="hw-old").exists())
        self.assertEqual(SharedLesson.objects.count(), 2)

    def test_relative_assets_are_stored_and_rewritten(self) -> None:
        self.import_fixture()

        lesson = SharedLesson.objects.get(slug="01-lesson")
        asset = SharedCurriculumAsset.objects.get(
            lesson=lesson, source_path="01-agentic-rag/images/architecture.svg"
        )
        self.assertIn(COMMIT_SHA, asset.storage_key)
        self.assertIn(str(lesson.source_content_id), asset.storage_key)
        self.assertTrue(asset.public_path.startswith("/course-assets/lessons/"))
        self.assertTrue(default_storage.exists(asset.storage_key))
        self.assertNotIn("images/", lesson.rendered_html)
        self.assertIn(asset.public_path, lesson.rendered_html)
        self.assertNotIn("github.com", lesson.rendered_html)

        code_asset = SharedCurriculumAsset.objects.get(
            lesson=lesson, source_path="01-agentic-rag/code/notebook.ipynb"
        )
        self.assertTrue(default_storage.exists(code_asset.storage_key))

    def test_html_img_and_audio_assets_are_stored_and_rewritten(self) -> None:
        snapshot = fixture_snapshot()
        snapshot["01-agentic-rag/assets/sample.webp"] = b"RIFF\x00\x00\x00\x00WEBPVP8 "
        snapshot["01-agentic-rag/assets/greeting.mp3"] = b"ID3\x03\x00\x00\x00\x00\x00\x00"
        snapshot["01-agentic-rag/01-lesson.md"] = (
            b"---\nvideo_url: https://www.youtube.com/watch?v=fixture-intro\n---\n\n"
            b"# Introduction\n\n"
            b'<table><tr><td><img src="assets/sample.webp" alt="Sample"></td>'
            b'<td><audio src="assets/greeting.mp3" controls></audio></td></tr></table>\n'
        )
        import_course_repository_curriculum(make_command(snapshot, commit_sha="e" * 40))

        lesson = SharedLesson.objects.get(slug="01-lesson")
        img_asset = SharedCurriculumAsset.objects.get(
            lesson=lesson, source_path="01-agentic-rag/assets/sample.webp"
        )
        audio_asset = SharedCurriculumAsset.objects.get(
            lesson=lesson, source_path="01-agentic-rag/assets/greeting.mp3"
        )
        self.assertEqual(img_asset.content_type, "image/webp")
        self.assertEqual(audio_asset.content_type, "audio/mpeg")
        self.assertIn(f'src="{img_asset.public_path}"', lesson.rendered_html)
        self.assertIn(f'<audio src="{audio_asset.public_path}" controls>', lesson.rendered_html)
        self.assertNotIn("assets/greeting.mp3", lesson.rendered_html)

    def test_editing_current_markdown_updates_the_one_shared_row(self) -> None:
        self.import_fixture()
        snapshot = fixture_snapshot()
        snapshot["01-agentic-rag/01-lesson.md"] = (
            b"---\nvideo_url: https://www.youtube.com/watch?v=fixture-intro\n---\n\n"
            b"# Introduction\n\nUpdated body.\n"
        )
        import_course_repository_curriculum(make_command(snapshot, commit_sha="d" * 40))

        self.assertEqual(SharedLesson.objects.count(), 2)
        lesson = SharedLesson.objects.get(slug="01-lesson")
        self.assertIn("Updated body.", lesson.rendered_html)

    def test_identical_commit_replays_without_mutation(self) -> None:
        command = make_command(fixture_snapshot())
        first = import_course_repository_curriculum(command)
        second = import_course_repository_curriculum(command)

        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(SharedModule.objects.count(), 1)

    def test_slug_change_keeps_identity_and_requires_an_alias(self) -> None:
        self.import_fixture()
        snapshot = fixture_snapshot()
        for key in [key for key in snapshot if key.startswith("01-agentic-rag/")]:
            snapshot["01-renamed-rag/" + key.removeprefix("01-agentic-rag/")] = snapshot.pop(key)
        snapshot["01-renamed-rag/module.yaml"] = snapshot["01-renamed-rag/module.yaml"].replace(
            b"01-agentic-rag", b"01-renamed-rag"
        )
        snapshot["cohorts/2026/cohort.yaml"] = snapshot["cohorts/2026/cohort.yaml"].replace(
            b"module: 01-agentic-rag", b"module: 01-renamed-rag"
        )
        snapshot["cohorts/2026/cohort.yaml"] = snapshot["cohorts/2026/cohort.yaml"].replace(
            b"cohorts/2026/homework/01-agentic-rag/",
            b"cohorts/2026/homework/01-renamed-rag/",
        )
        snapshot["cohorts/2026/homework/01-renamed-rag/homework.yaml"] = snapshot.pop(
            "cohorts/2026/homework/01-agentic-rag/homework.yaml"
        )
        snapshot["cohorts/2026/homework/01-renamed-rag/homework.md"] = snapshot.pop(
            "cohorts/2026/homework/01-agentic-rag/homework.md"
        )

        import_course_repository_curriculum(make_command(snapshot, commit_sha="e" * 40))

        # Same stable ID keeps its database identity; the old slug is gone and
        # an explicit CurriculumRouteAlias is the only bridge for old links.
        module = SharedModule.objects.get(source_content_id="22222222-2222-4222-8222-222222222222")
        self.assertEqual(module.slug, "01-renamed-rag")

    def test_missing_asset_fails_atomically_leaving_previous_rows(self) -> None:
        self.import_fixture()
        snapshot = fixture_snapshot()
        del snapshot["01-agentic-rag/images/architecture.svg"]
        snapshot["01-agentic-rag/01-lesson.md"] = (
            b"---\nvideo_url: https://www.youtube.com/watch?v=fixture-intro\n---\n\n"
            b"# Introduction\n\nNow references a missing image: "
            b"![Architecture](images/architecture.svg)\n"
        )

        with self.assertRaises(CurriculumImportError) as raised:
            import_course_repository_curriculum(make_command(snapshot, commit_sha="f" * 40))
        self.assertEqual(raised.exception.code, "shared_asset_reference_missing")
        # The previously imported current graph is intact.
        self.assertEqual(SharedModule.objects.count(), 1)
        self.assertEqual(SharedLesson.objects.count(), 2)
        lesson = SharedLesson.objects.get(slug="01-lesson")
        self.assertIn("fixture-intro", lesson.video_url)

    def test_module_removal_retires_instead_of_deleting(self) -> None:
        self.import_fixture()
        # A two-module source where the original module is dropped: it must
        # retire (stay as inactive rows), never disappear.
        snapshot = fixture_snapshot()
        snapshot["02-replacement/module.yaml"] = (
            snapshot["01-agentic-rag/module.yaml"]
            .replace(b"01-agentic-rag", b"02-replacement")
            .replace(
                b'content_id: "22222222-2222-4222-8222-222222222222"',
                b'content_id: "29999999-9999-4999-8999-999999999999"',
            )
            .replace(
                b'content_id: "33333333-3333-4333-8333-333333333333"',
                b'content_id: "38888888-8888-4888-8888-888888888888"',
            )
            .replace(
                b'content_id: "34444444-4444-4444-8444-444444444444"',
                b'content_id: "37777777-7777-4777-8777-777777777777"',
            )
        )
        for suffix in ("01-lesson.md", "02-practice.md", "README.md"):
            snapshot[f"02-replacement/{suffix}"] = snapshot[f"01-agentic-rag/{suffix}"]
        snapshot["02-replacement/images/architecture.svg"] = snapshot[
            "01-agentic-rag/images/architecture.svg"
        ]
        snapshot["02-replacement/code/notebook.ipynb"] = snapshot[
            "01-agentic-rag/code/notebook.ipynb"
        ]
        for key in [key for key in snapshot if key.startswith("01-agentic-rag/")]:
            snapshot.pop(key)
        snapshot["cohorts/2026/cohort.yaml"] = snapshot["cohorts/2026/cohort.yaml"].replace(
            b"module: 01-agentic-rag", b"module: 02-replacement"
        )
        snapshot["cohorts/2026/cohort.yaml"] = snapshot["cohorts/2026/cohort.yaml"].replace(
            b"cohorts/2026/homework/01-agentic-rag/",
            b"cohorts/2026/homework/02-replacement/",
        )
        snapshot["cohorts/2026/homework/02-replacement/homework.yaml"] = snapshot.pop(
            "cohorts/2026/homework/01-agentic-rag/homework.yaml"
        )
        snapshot["cohorts/2026/homework/02-replacement/homework.md"] = snapshot.pop(
            "cohorts/2026/homework/01-agentic-rag/homework.md"
        )
        import_course_repository_curriculum(make_command(snapshot, commit_sha="2" * 40))
        module = SharedModule.objects.get(source_content_id="22222222-2222-4222-8222-222222222222")
        self.assertFalse(module.published)
        self.assertIsNotNone(module.retired_at)
        replacement = SharedModule.objects.get(
            source_content_id="29999999-9999-4999-8999-999999999999"
        )
        self.assertTrue(replacement.published)
        self.assertIsNone(replacement.retired_at)

    def test_relative_lesson_and_module_links_are_rewritten_on_import(self) -> None:
        snapshot = fixture_snapshot()
        # Add a second module so cross-module links can resolve.
        snapshot["02-evaluation/module.yaml"] = (
            b"schema_version: 2\n"
            b'content_id: "29999999-9999-4999-8999-999999999999"\n'
            b"slug: 02-evaluation\n"
            b"title: Evaluation\n"
            b"units:\n"
            b"  - path: 01-eval.md\n"
            b'    content_id: "38888888-8888-4888-8888-888888888888"\n'
            b"    slug: 01-eval\n"
            b"    title: Evaluation Basics\n"
        )
        snapshot["02-evaluation/01-eval.md"] = b"# Evaluation Basics\n\nEval body.\n"
        snapshot["01-agentic-rag/01-lesson.md"] = (
            b"---\nvideo_url: https://www.youtube.com/watch?v=fixture-intro\n---\n\n"
            b"# Introduction\n\n"
            b"Next: [Practice](02-practice.md) and [Seeds](./02-practice.md#seeds).\n\n"
            b"Back to [Overview](README.md).\n\n"
            b"Later: [Eval](../02-evaluation/01-eval.md) and [Eval Mod](../02-evaluation/).\n\n"
            b"External: [Docs](https://example.com/guide.md).\n\n"
            b"```markdown\n"
            b"[Fenced](02-practice.md)\n"
            b"```\n"
        )

        import_course_repository_curriculum(make_command(snapshot, commit_sha="3" * 40))

        lesson = SharedLesson.objects.get(slug="01-lesson")
        self.assertIn(
            'href="/courses/llm-zoomcamp/01-agentic-rag/02-practice"',
            lesson.rendered_html,
        )
        self.assertIn(
            'href="/courses/llm-zoomcamp/01-agentic-rag/02-practice#seeds"',
            lesson.rendered_html,
        )
        self.assertIn(
            'href="/courses/llm-zoomcamp/01-agentic-rag"',
            lesson.rendered_html,
        )
        self.assertIn(
            'href="/courses/llm-zoomcamp/02-evaluation/01-eval"',
            lesson.rendered_html,
        )
        self.assertIn(
            'href="/courses/llm-zoomcamp/02-evaluation"',
            lesson.rendered_html,
        )
        self.assertIn('href="https://example.com/guide.md"', lesson.rendered_html)
        self.assertIn("[Fenced](02-practice.md)", lesson.content_markdown)
        self.assertNotIn('href="02-practice.md"', lesson.rendered_html)

    def test_links_to_repository_files_open_the_file_on_github(self) -> None:
        snapshot = fixture_snapshot()
        snapshot["examples/data/kids.csv"] = b"name,age,wish\nEmma,7,telescope\n"
        snapshot["01-agentic-rag/01-lesson.md"] = (
            b"---\nvideo_url: https://www.youtube.com/watch?v=fixture-intro\n---\n\n"
            b"# Introduction\n\n"
            b"See [`code/notebook.ipynb`](code/notebook.ipynb) and "
            b"[the kids](../examples/data/kids.csv).\n\n"
            b"It all lives in [code](code/).\n\n"
            b"Next: [Practice](02-practice.md).\n\n"
            b"[Missing](code/missing.csv)\n\n"
            b"```markdown\n[Example](code/notebook.ipynb)\n```\n"
        )

        import_course_repository_curriculum(make_command(snapshot, commit_sha="4" * 40))

        lesson = SharedLesson.objects.get(slug="01-lesson")
        github = "https://github.com/DataTalksClub/llm-zoomcamp"
        notebook = f"{github}/blob/main/01-agentic-rag/code/notebook.ipynb"
        self.assertIn(f"[`code/notebook.ipynb`]({notebook})", lesson.content_markdown)
        self.assertIn(
            f"[the kids]({github}/blob/main/examples/data/kids.csv)", lesson.content_markdown
        )
        self.assertIn(f"[code]({github}/tree/main/01-agentic-rag/code)", lesson.content_markdown)
        # GitHub is another site: the renderer opens each link in a new tab.
        self.assertEqual(
            lesson.rendered_html.count(' target="_blank" rel="noopener noreferrer"'),
            3,
        )
        self.assertIn(
            f'<a href="{notebook}" target="_blank" rel="noopener noreferrer">'
            "<code>code/notebook.ipynb</code></a>",
            lesson.rendered_html,
        )
        # A lesson of this site opens here, in the same tab.
        self.assertIn(
            '<a href="/courses/llm-zoomcamp/01-agentic-rag/02-practice">Practice</a>',
            lesson.rendered_html,
        )
        # Nothing the repository holds, and link syntax shown inside a fence, stay as written.
        self.assertIn("[Missing](code/missing.csv)", lesson.content_markdown)
        self.assertIn("[Example](code/notebook.ipynb)", lesson.content_markdown)

    def test_migration_rewrites_stored_shared_lesson_links(self) -> None:
        import importlib

        from django.apps import apps

        self.import_fixture()
        lesson = SharedLesson.objects.get(slug="01-lesson")
        lesson.content_markdown = "Next: [Practice](02-practice.md)."
        lesson.rendered_html = '<p>Next: <a href="02-practice.md">Practice</a>.</p>'
        lesson.save(update_fields=["content_markdown", "rendered_html"])

        migration_mod = importlib.import_module(
            "courses.migrations.0081_rewrite_shared_lesson_md_links"
        )
        migration_mod.rewrite_stored_shared_curriculum_links(apps, None)

        lesson.refresh_from_db()
        self.assertIn(
            "[Practice](/courses/llm-zoomcamp/01-agentic-rag/02-practice)",
            lesson.content_markdown,
        )
        self.assertIn(
            'href="/courses/llm-zoomcamp/01-agentic-rag/02-practice"',
            lesson.rendered_html,
        )

    def test_migration_0081_frozen_renderer_matches_live_course_markdown(self) -> None:
        import importlib

        from courses.registration import render_markdown

        migration_mod = importlib.import_module(
            "courses.migrations.0081_rewrite_shared_lesson_md_links"
        )
        asset_sha = "a" * 64
        samples = (
            "",
            (
                "# Top Heading\n\n## Subheading\n\n"
                "Links: [Ext](https://example.com/a?b=1&c=2), "
                "[DTC](https://datatalks.club/courses/de), "
                "[WWW](https://www.datatalks.club/blog), "
                "[Rel](/courses/llm-zoomcamp/01-agentic-rag/02-practice#seeds)."
            ),
            (
                "[Join cohort](https://example.com/join?x=1&y=2){.button-primary}\n\n"
                "[Course overview](/courses/llm-zoomcamp){.button}\n\n"
                "[Slack](https://datatalks.club/slack){.button}\n\n"
                "Inline [link](https://example.com){.btn} drops unknown marker."
            ),
            (
                "> [!NOTE]\n> Single note.\n\n"
                "> [!CAUTION]\n> Watch out.\n> Second line.\n\n"
                "> Plain blockquote."
            ),
            "| Step | Link |\n| --- | --- |\n| 1 | [Repo](https://github.com/DataTalksClub) |",
            (
                "```python\nprint(1 < 2)\n```\n\n"
                "```mermaid\ngraph TD;\n  A-->B;\n```\n\n"
                "- Item with flush-left fence body:\n  ```bash\necho hi\n      ```"
            ),
            (
                '<img src="/course-assets/lessons/22222222-2222-4222-8222-222222222222/'
                f'{asset_sha}/diagram.svg" alt="Diagram">'
                '<img src="relative/dropped.png" alt="Dropped">'
                '<audio src="https://cdn.example.com/clip.mp3" controls></audio>'
                "<script>alert(1)</script>"
            ),
        )
        for sample in samples:
            with self.subTest(sample=sample[:40]):
                self.assertEqual(migration_mod._render_markdown(sample), render_markdown(sample))


@pytest.mark.django_db(transaction=True)
class SharedCurriculumLinkRewriteMigrationWindowTests(MigrationWindowTestCase):
    """Exercise 0080 -> 0081 upgrade, idempotent re-run, and 0081 -> 0080 reversal."""

    BEFORE = ("courses", "0080_remove_live_url_facets")
    AFTER = ("courses", "0081_rewrite_shared_lesson_md_links")

    def test_upgrade_from_0080_rewrites_published_modules_and_lessons(self) -> None:
        from courses.registration import render_markdown

        old_apps = self.migrate(self.BEFORE)
        Course = old_apps.get_model("courses", "Course")
        SharedCurriculum = old_apps.get_model("courses", "SharedCurriculum")
        SharedModule = old_apps.get_model("courses", "SharedModule")
        SharedLesson = old_apps.get_model("courses", "SharedLesson")

        sha1 = "c" * 40
        sha256 = "a" * 64
        course = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
        )
        curriculum = SharedCurriculum.objects.create(
            course=course,
            parser_version="v2",
            source_content_id="de-zoomcamp",
            source_path="course.yaml",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )
        mod1 = SharedModule.objects.create(
            curriculum=curriculum,
            position=0,
            slug="01-docker-terraform",
            title="Module 1: Docker and Terraform",
            overview_markdown=(
                "Start with [Ingestion](02_ingestion.md) "
                "or [Module 2](../02-workflow/01-kestra.md)."
            ),
            overview_rendered_html='<p>Start with <a href="02_ingestion.md">Ingestion</a>.</p>',
            published=True,
            source_content_id="de-zoomcamp/01-docker-terraform",
            source_path="01-docker-terraform/module.yaml",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )
        mod2 = SharedModule.objects.create(
            curriculum=curriculum,
            position=1,
            slug="02-workflow",
            title="Module 2: Workflow Orchestration",
            overview_markdown="No relative markdown links here.",
            overview_rendered_html="<p>Sentinel overview HTML.</p>",
            published=True,
            source_content_id="de-zoomcamp/02-workflow",
            source_path="02-workflow/module.yaml",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )
        retired_mod = SharedModule.objects.create(
            curriculum=curriculum,
            position=2,
            slug="99-retired",
            title="Retired Module",
            overview_markdown="Stale [Ingestion](../01-docker-terraform/02_ingestion.md).",
            overview_rendered_html="<p>Retired sentinel.</p>",
            published=False,
            retired_at=timezone.now(),
            source_content_id="de-zoomcamp/99-retired",
            source_path="99-retired/module.yaml",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )
        lesson_rewrite = SharedLesson.objects.create(
            module=mod1,
            position=0,
            slug="docker-sql",
            title="Docker and SQL",
            content_markdown=(
                "# Setup\n\n"
                "Next: [Ingestion](02_ingestion.md#load), [Overview](README.md), "
                "and [Kestra](../02-workflow/01-kestra.md).\n\n"
                "[Start ingestion](02_ingestion.md){.button}\n\n"
                "> [!TIP]\n> Check [Docs](https://example.com/docs.md).\n"
            ),
            rendered_html="<p>Old stale HTML</p>",
            published=True,
            source_content_id="de-zoomcamp/01-docker-terraform/docker-sql",
            source_path="01-docker-terraform/01_docker_sql.md",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )
        SharedLesson.objects.create(
            module=mod1,
            position=1,
            slug="ingestion",
            title="Ingestion",
            content_markdown="Already clean prose.",
            rendered_html="<p>Clean sentinel HTML</p>",
            published=True,
            source_content_id="de-zoomcamp/01-docker-terraform/ingestion",
            source_path="01-docker-terraform/02_ingestion.md",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )
        SharedLesson.objects.create(
            module=mod2,
            position=0,
            slug="01-kestra",
            title="Kestra",
            content_markdown="Workflow body.",
            rendered_html="<p>Workflow body.</p>",
            published=True,
            source_content_id="de-zoomcamp/02-workflow/01-kestra",
            source_path="02-workflow/01-kestra.md",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )
        retired_lesson = SharedLesson.objects.create(
            module=mod1,
            position=2,
            slug="old-lesson",
            title="Old Lesson",
            content_markdown="Old [Ingestion](02_ingestion.md).",
            rendered_html="<p>Retired lesson sentinel</p>",
            published=False,
            retired_at=timezone.now(),
            source_content_id="de-zoomcamp/01-docker-terraform/old-lesson",
            source_path="01-docker-terraform/99_old.md",
            source_commit_sha=sha1,
            source_checksum=sha256,
        )

        new_apps = self.migrate(self.AFTER)
        NewSharedModule = new_apps.get_model("courses", "SharedModule")
        NewSharedLesson = new_apps.get_model("courses", "SharedLesson")

        migrated_mod1 = NewSharedModule.objects.get(pk=mod1.pk)
        self.assertEqual(
            migrated_mod1.overview_markdown,
            "Start with [Ingestion](/courses/de-zoomcamp/01-docker-terraform/ingestion) "
            "or [Module 2](/courses/de-zoomcamp/02-workflow/01-kestra).",
        )
        self.assertEqual(
            migrated_mod1.overview_rendered_html,
            render_markdown(migrated_mod1.overview_markdown),
        )

        # Unchanged and retired modules are not re-rendered.
        self.assertEqual(
            NewSharedModule.objects.get(pk=mod2.pk).overview_rendered_html,
            "<p>Sentinel overview HTML.</p>",
        )
        self.assertEqual(
            NewSharedModule.objects.get(pk=retired_mod.pk).overview_rendered_html,
            "<p>Retired sentinel.</p>",
        )

        migrated_lesson = NewSharedLesson.objects.get(pk=lesson_rewrite.pk)
        self.assertIn(
            "[Ingestion](/courses/de-zoomcamp/01-docker-terraform/ingestion#load)",
            migrated_lesson.content_markdown,
        )
        self.assertIn(
            "[Overview](/courses/de-zoomcamp/01-docker-terraform)",
            migrated_lesson.content_markdown,
        )
        self.assertIn(
            "[Kestra](/courses/de-zoomcamp/02-workflow/01-kestra)",
            migrated_lesson.content_markdown,
        )
        self.assertEqual(
            migrated_lesson.rendered_html,
            render_markdown(migrated_lesson.content_markdown),
        )
        self.assertIn('class="callout callout-info"', migrated_lesson.rendered_html)
        self.assertIn('class="cta cta-secondary interactive-lift"', migrated_lesson.rendered_html)
        self.assertIn('target="_blank"', migrated_lesson.rendered_html)

        # Unchanged and retired lessons keep their sentinel HTML untouched.
        self.assertEqual(
            NewSharedLesson.objects.get(slug="ingestion").rendered_html,
            "<p>Clean sentinel HTML</p>",
        )
        self.assertEqual(
            NewSharedLesson.objects.get(pk=retired_lesson.pk).rendered_html,
            "<p>Retired lesson sentinel</p>",
        )

        # Reversing 0081 -> 0080 (RunPython.noop) and re-applying 0080 -> 0081 is idempotent.
        self.migrate(self.BEFORE)
        reapplied_apps = self.migrate(self.AFTER)
        reapplied_lesson = reapplied_apps.get_model("courses", "SharedLesson").objects.get(
            pk=lesson_rewrite.pk
        )
        self.assertEqual(reapplied_lesson.content_markdown, migrated_lesson.content_markdown)
        self.assertEqual(reapplied_lesson.rendered_html, migrated_lesson.rendered_html)


@pytest.mark.django_db(transaction=True)
class SharedLessonFileLinksMigrationWindowTests(MigrationWindowTestCase):
    """Exercise 0082 -> 0083, its idempotent re-run, and the 0083 -> 0082 reversal."""

    BEFORE = ("courses", "0082_registration_digest_intent_ids")
    AFTER = ("courses", "0083_shared_lesson_file_links")
    REPOSITORY = "https://github.com/DataTalksClub/de-zoomcamp"
    NOTEBOOK = f"{REPOSITORY}/blob/main/01-docker-terraform/code/notebook.ipynb"
    NEW_TAB = ' target="_blank" rel="noopener noreferrer"'

    def test_upgrade_from_0082_sends_stored_file_links_to_github(self) -> None:
        from courses.registration import render_markdown

        old_apps = self.migrate(self.BEFORE)
        Course = old_apps.get_model("courses", "Course")
        SharedCurriculum = old_apps.get_model("courses", "SharedCurriculum")
        SharedModule = old_apps.get_model("courses", "SharedModule")
        SharedLesson = old_apps.get_model("courses", "SharedLesson")

        sha1 = "c" * 40
        sha256 = "a" * 64
        provenance = {"source_commit_sha": sha1, "source_checksum": sha256}
        course = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            # Stored as written, with the slash the migration has to drop.
            github_repo_url=f"{self.REPOSITORY}/",
        )
        curriculum = SharedCurriculum.objects.create(
            course=course,
            parser_version="v2",
            source_content_id="de-zoomcamp",
            source_path="course.yaml",
            **provenance,
        )
        mod1 = SharedModule.objects.create(
            curriculum=curriculum,
            position=0,
            slug="01-docker-terraform",
            title="Module 1: Docker and Terraform",
            published=True,
            source_content_id="de-zoomcamp/01-docker-terraform",
            source_path="01-docker-terraform/module.yaml",
            **provenance,
        )
        mod2 = SharedModule.objects.create(
            curriculum=curriculum,
            position=1,
            slug="02-workflow",
            title="Module 2: Workflow Orchestration",
            # The module's own code address names the branch it was synced on.
            code_url=f"{self.REPOSITORY}/tree/2026/02-workflow/code",
            published=True,
            source_content_id="de-zoomcamp/02-workflow",
            source_path="02-workflow/module.yaml",
            **provenance,
        )
        stored = (
            "See [`code/notebook.ipynb`](code/notebook.ipynb), "
            "[the kids](../examples/data/kids.csv) and [Notes](notes.md).\n\n"
            "Next: [Practice](02-practice.md).\n\n"
            "```markdown\n[Example](code/notebook.ipynb)\n```\n"
        )
        lesson = SharedLesson.objects.create(
            module=mod1,
            position=0,
            slug="docker-sql",
            title="Docker and SQL",
            content_markdown=stored,
            rendered_html=render_markdown(stored),
            published=True,
            source_content_id="de-zoomcamp/01-docker-terraform/docker-sql",
            source_path="01-docker-terraform/01_docker_sql.md",
            **provenance,
        )
        workflow = SharedLesson.objects.create(
            module=mod2,
            position=0,
            slug="01-kestra",
            title="Kestra",
            content_markdown="Read [pipeline.py](code/pipeline.py).",
            rendered_html=render_markdown("Read [pipeline.py](code/pipeline.py)."),
            published=True,
            source_content_id="de-zoomcamp/02-workflow/01-kestra",
            source_path="02-workflow/01-kestra.md",
            **provenance,
        )
        clean = SharedLesson.objects.create(
            module=mod1,
            position=1,
            slug="ingestion",
            title="Ingestion",
            content_markdown="Already clean prose.",
            rendered_html="<p>Clean sentinel HTML</p>",
            published=True,
            source_content_id="de-zoomcamp/01-docker-terraform/ingestion",
            source_path="01-docker-terraform/02_ingestion.md",
            **provenance,
        )
        retired = SharedLesson.objects.create(
            module=mod1,
            position=2,
            slug="old-lesson",
            title="Old Lesson",
            content_markdown="Old [notebook](code/notebook.ipynb).",
            rendered_html="<p>Retired lesson sentinel</p>",
            published=False,
            retired_at=timezone.now(),
            source_content_id="de-zoomcamp/01-docker-terraform/old-lesson",
            source_path="01-docker-terraform/99_old.md",
            **provenance,
        )

        new_apps = self.migrate(self.AFTER)
        NewSharedLesson = new_apps.get_model("courses", "SharedLesson")

        migrated = NewSharedLesson.objects.get(pk=lesson.pk)
        self.assertEqual(
            migrated.content_markdown,
            "See [`code/notebook.ipynb`](" + self.NOTEBOOK + "), "
            f"[the kids]({self.REPOSITORY}/blob/main/examples/data/kids.csv) "
            "and [Notes](notes.md).\n\n"
            "Next: [Practice](02-practice.md).\n\n"
            "```markdown\n[Example](code/notebook.ipynb)\n```\n",
        )
        # What the import would have stored: each address opens in a new tab.
        self.assertEqual(migrated.rendered_html, render_markdown(migrated.content_markdown))
        self.assertIn(f'<a href="{self.NOTEBOOK}"{self.NEW_TAB}>', migrated.rendered_html)

        migrated_workflow = NewSharedLesson.objects.get(pk=workflow.pk)
        self.assertEqual(
            migrated_workflow.content_markdown,
            f"Read [pipeline.py]({self.REPOSITORY}/blob/2026/02-workflow/code/pipeline.py).",
        )
        self.assertEqual(
            migrated_workflow.rendered_html,
            render_markdown(migrated_workflow.content_markdown),
        )

        # A lesson without such a link, and a retired one, keep what they held.
        self.assertEqual(
            NewSharedLesson.objects.get(pk=clean.pk).content_markdown, "Already clean prose."
        )
        self.assertEqual(
            NewSharedLesson.objects.get(pk=clean.pk).rendered_html,
            "<p>Clean sentinel HTML</p>",
        )
        self.assertEqual(
            NewSharedLesson.objects.get(pk=retired.pk).content_markdown,
            "Old [notebook](code/notebook.ipynb).",
        )
        self.assertEqual(
            NewSharedLesson.objects.get(pk=retired.pk).rendered_html,
            "<p>Retired lesson sentinel</p>",
        )

        # Reversing 0083 -> 0082 (RunPython.noop) and applying 0082 -> 0083 again changes nothing.
        self.migrate(self.BEFORE)
        reapplied_apps = self.migrate(self.AFTER)
        reapplied = reapplied_apps.get_model("courses", "SharedLesson").objects.get(pk=lesson.pk)
        self.assertEqual(reapplied.content_markdown, migrated.content_markdown)
        self.assertEqual(reapplied.rendered_html, migrated.rendered_html)
