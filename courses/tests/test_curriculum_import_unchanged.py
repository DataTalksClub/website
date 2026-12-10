"""A curriculum re-import that changes nothing writes nothing (intake 78b03d11).

Every course-repository push re-imports the whole curriculum.  The importer
saved every course, cohort, module, lesson, asset, placement, homework and
question row whatever it read, so a push that touched no curriculum file still
bumped the anonymous page cache's course families (16 course-catalogue and 13
courses bumps from 4 imports in one hour on 9 Dec 2026).  A row now saves only
when a column other than the commit it was read at changes.
"""

from __future__ import annotations

from collections import Counter
from unittest import mock

from django.db.models.signals import post_delete, post_save
from django.test import TestCase, override_settings

from core.page_cache import _write_kind
from courses.models import SharedLesson
from courses.services.curriculum_import import import_course_repository_curriculum
from courses.tests.test_shared_curriculum_import import fixture_snapshot, make_command


class _PublicWrites:
    """Counts saves and deletes of models whose writes reach public pages."""

    def __init__(self) -> None:
        self.seen: Counter[str] = Counter()

    def __call__(self, sender, **kwargs) -> None:  # noqa: ANN001 - signal receiver
        if _write_kind(sender) != "private":
            self.seen[sender._meta.label_lower] += 1

    def __enter__(self) -> _PublicWrites:
        post_save.connect(self, weak=False, dispatch_uid="test-unchanged-import-save")
        post_delete.connect(self, weak=False, dispatch_uid="test-unchanged-import-delete")
        return self

    def __exit__(self, *exc: object) -> None:
        post_save.disconnect(dispatch_uid="test-unchanged-import-save")
        post_delete.disconnect(dispatch_uid="test-unchanged-import-delete")


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class UnchangedCurriculumImportTests(TestCase):
    def test_new_commit_with_identical_files_saves_nothing_and_bumps_nothing(self) -> None:
        import_course_repository_curriculum(make_command(fixture_snapshot()))

        with (
            _PublicWrites() as writes,
            mock.patch("core.page_cache.invalidate_anonymous_page_cache") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = import_course_repository_curriculum(
                make_command(fixture_snapshot(), commit_sha="d" * 40)
            )

        self.assertFalse(result.replayed)
        self.assertEqual(dict(writes.seen), {})
        bump.assert_not_called()

    def test_an_edited_lesson_still_saves_and_bumps_the_courses_family(self) -> None:
        import_course_repository_curriculum(make_command(fixture_snapshot()))
        snapshot = fixture_snapshot()
        snapshot["01-agentic-rag/01-lesson.md"] = (
            b"---\nvideo_url: https://www.youtube.com/watch?v=fixture-intro\n---\n\n"
            b"# Introduction\n\nEdited body.\n"
        )

        with (
            _PublicWrites() as writes,
            mock.patch("core.page_cache.invalidate_anonymous_page_cache") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            import_course_repository_curriculum(make_command(snapshot, commit_sha="e" * 40))

        self.assertEqual(writes.seen["courses.sharedlesson"], 1)
        self.assertIn("Edited body.", SharedLesson.objects.get(slug="01-lesson").rendered_html)
        families = {call.kwargs.get("family") for call in bump.call_args_list}
        self.assertIn("courses", families)
