"""Rewrite relative .md links in stored SharedLesson and SharedModule markdown."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from community_base.curriculum.md_links import MODULE_OVERVIEW_SENTINEL, rewrite_md_links
from django.db import migrations


def rewrite_stored_shared_curriculum_links(apps, schema_editor):
    from courses.registration import render_markdown

    SharedCurriculum = apps.get_model("courses", "SharedCurriculum")
    SharedModule = apps.get_model("courses", "SharedModule")
    SharedLesson = apps.get_model("courses", "SharedLesson")

    for curriculum in SharedCurriculum.objects.select_related("course").all():
        course_slug = curriculum.course.slug
        modules = list(
            SharedModule.objects.filter(
                curriculum=curriculum,
                published=True,
                retired_at__isnull=True,
            )
        )
        if not modules:
            continue

        lessons_by_module: dict[int, list[Any]] = {mod.pk: [] for mod in modules}
        for lesson in SharedLesson.objects.filter(
            module_id__in=lessons_by_module,
            published=True,
            retired_at__isnull=True,
        ):
            lessons_by_module[lesson.module_id].append(lesson)

        unit_lookup: dict[str, dict[str, Any]] = {}
        for mod in modules:
            dir_name = PurePosixPath(mod.source_path).parent.name if mod.source_path else ""
            files: dict[str, str] = {"README.md": MODULE_OVERVIEW_SENTINEL}
            for lesson in lessons_by_module[mod.pk]:
                if lesson.source_path:
                    files[PurePosixPath(lesson.source_path).name] = lesson.slug
                if lesson.slug:
                    files.setdefault(f"{lesson.slug}.md", lesson.slug)
            unit_lookup[mod.slug] = {
                "dir_name": dir_name or mod.slug,
                "files": files,
                "children": {},
            }

        for mod in modules:
            if mod.overview_markdown:
                rewritten_overview = rewrite_md_links(
                    mod.overview_markdown,
                    course_slug=course_slug,
                    module_slug=mod.slug,
                    unit_lookup=unit_lookup,
                    source_path=mod.source_path or None,
                )
                if rewritten_overview != mod.overview_markdown:
                    mod.overview_markdown = rewritten_overview
                    mod.overview_rendered_html = render_markdown(rewritten_overview)
                    mod.save(update_fields=["overview_markdown", "overview_rendered_html"])

            for lesson in lessons_by_module[mod.pk]:
                if not lesson.content_markdown:
                    continue
                rewritten = rewrite_md_links(
                    lesson.content_markdown,
                    course_slug=course_slug,
                    module_slug=mod.slug,
                    unit_lookup=unit_lookup,
                    source_path=lesson.source_path or None,
                )
                if rewritten != lesson.content_markdown:
                    lesson.content_markdown = rewritten
                    lesson.rendered_html = render_markdown(rewritten)
                    lesson.save(update_fields=["content_markdown", "rendered_html"])


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0080_remove_live_url_facets"),
    ]

    operations = [
        migrations.RunPython(
            rewrite_stored_shared_curriculum_links,
            migrations.RunPython.noop,
        ),
    ]
