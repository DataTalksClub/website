"""Send the file links of stored shared lessons to those files on GitHub.

The importer resolves a lesson's link to a notebook, a dataset or a directory
as it resolves a module README's: the file's address on GitHub, on the synced
branch, which the course renderer opens in a new tab. Lessons stored before
that still carry such a link as the author's repository path, which on this
site is a path that cannot exist. This gives them the address the import
would have stored.

The repository's tree is not at hand here, so every such link is taken for a
file, or for a directory when it was written with a trailing slash. A link
that reads the other way still arrives: GitHub answers the ``blob`` address of
a directory, and the ``tree`` address of a file, with a redirect to the right
one. The next import of the repository stores each one exactly.
"""

from __future__ import annotations

from django.db import migrations

import courses.lesson_file_links

#: The branch every registered course repository syncs from, for a module
#: whose own code address does not name the branch it was synced on.
DEFAULT_BRANCH = "main"


def _code_branch(code_url: str, repository_url: str) -> str:
    """The synced branch, as the module's own code address on GitHub names it."""

    prefix = f"{repository_url}/"
    if not code_url.startswith(prefix):
        return ""
    tail = code_url[len(prefix) :].split("/")
    if len(tail) >= 2 and tail[0] in ("tree", "blob") and tail[1]:
        return tail[1]
    return ""


def resolve_stored_lesson_file_links(apps, schema_editor):
    del schema_editor
    Course = apps.get_model("courses", "Course")
    SharedModule = apps.get_model("courses", "SharedModule")
    SharedLesson = apps.get_model("courses", "SharedLesson")

    def locate(path: str, directory_link: bool) -> str | None:
        del path
        return "tree" if directory_link else "blob"

    for course in Course.objects.exclude(github_repo_url=""):
        repository_url = (course.github_repo_url or "").strip().rstrip("/")
        if not repository_url:
            continue
        modules = SharedModule.objects.filter(
            curriculum__course_id=course.pk,
            published=True,
            retired_at__isnull=True,
        )
        for module in modules:
            branch = _code_branch(module.code_url or "", repository_url) or DEFAULT_BRANCH
            lessons = SharedLesson.objects.filter(
                module_id=module.pk,
                published=True,
                retired_at__isnull=True,
            )
            for lesson in lessons:
                markdown, addresses = courses.lesson_file_links.rewrite_lesson_file_links(
                    lesson.content_markdown,
                    repository_url=repository_url,
                    branch=branch,
                    source_path=lesson.source_path or "",
                    locate=locate,
                )
                if not addresses:
                    continue
                lesson.content_markdown = markdown
                lesson.rendered_html = courses.lesson_file_links.tag_lesson_file_links(
                    lesson.rendered_html, addresses
                )
                lesson.save(update_fields=["content_markdown", "rendered_html"])


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0082_registration_digest_intent_ids"),
    ]

    operations = [
        migrations.RunPython(
            resolve_stored_lesson_file_links,
            migrations.RunPython.noop,
        ),
    ]
