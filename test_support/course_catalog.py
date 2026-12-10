"""Deterministic course-family fixtures for the public course surfaces.

Public course pages read ``courses.Course`` / ``courses.Cohort`` directly, so their tests
need real rows.  They must not be built through ``courses.services.local_course_seed``:
that seed writes the cohorts of one pinned upstream revision, and a test standing on it
would silently assert the pin rather than the behaviour under test.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

from courses.models.cohort import Cohort, CohortBuildItem, Course
from courses.models.curriculum import Module
from courses.models.homework import Homework
from courses.models.project import Project
from courses.models.shared_curriculum import SharedCurriculum, SharedModule


def make_family(slug: str, title: str, *, visible: bool = True) -> Course:
    family, _created = Course.objects.get_or_create(
        slug=slug,
        defaults={"title": title, "visible": visible},
    )
    if family.title != title or family.visible != visible:
        family.title = title
        family.visible = visible
        family.save(update_fields=["title", "visible"])
    return family


def make_shared_modules(family: Course, count: int, *, unpublished: int = 0) -> None:
    """Give a family a shared curriculum of ``count`` published modules.

    ``Course.duration_weeks`` counts them: (modules + 1) + 3 x projects to pass.
    ``unpublished`` adds modules that are not published, which it skips.
    """

    def provenance(path: str) -> dict[str, str]:
        return {
            "source_content_id": str(uuid.uuid4()),
            "source_path": path,
            "source_commit_sha": "a" * 40,
            "source_checksum": "b" * 64,
        }

    curriculum = SharedCurriculum.objects.create(
        course=family, parser_version="course-repository-v2", **provenance("course.yaml")
    )
    for position in range(count + unpublished):
        SharedModule.objects.create(
            curriculum=curriculum,
            position=position,
            slug=f"{position + 1:02d}-module",
            title=f"Module {position + 1}",
            published=position < count,
            **provenance(f"{position + 1:02d}-module/module.yaml"),
        )


def drop_cohort(slug: str) -> None:
    """Delete one cohort and the curriculum that protects it.

    ``Module.terminal_homework`` is ``PROTECT``, so a cohort that carries modules cannot
    be deleted homework-first.  Tests that replace a fixture cohort use this instead of
    deleting the row directly.
    """

    Module.objects.filter(cohort__slug=slug).delete()
    Cohort.objects.filter(slug=slug).delete()


def make_cohort(
    family: Course,
    year: int,
    *,
    slug: str | None = None,
    title: str | None = None,
    visible: bool = True,
    start_date: date | None = None,
    homework_count: int = 0,
    project_count: int = 0,
    module_titles: Sequence[str] = (),
    delivery_format: str = "",
    promo_summary: str = "",
    build_items: Sequence[str] = (),
    featured: bool = False,
) -> Cohort:
    """Build one cohort, optionally with the modules its curriculum source defines.

    ``module_titles`` is opt-in and defaults to none, so a cohort is module-less unless a
    caller states the curriculum it stands for.  Each module needs a terminal homework, so
    a caller asking for modules must ask for at least as many homeworks.
    """

    if len(module_titles) > homework_count:
        raise ValueError("A module-format cohort needs one homework per module.")
    cohort = Cohort.objects.create(
        course=family,
        slug=slug or f"{family.slug}-{year}",
        identifier=str(year),
        year=year,
        title=title or f"{family.title} {year}",
        description="",
        visible=visible,
        start_date=start_date or date(year, 8, 31),
        delivery_format=delivery_format,
        promo_summary=promo_summary,
        featured=featured,
    )
    for position, text in enumerate(build_items):
        CohortBuildItem.objects.create(cohort=cohort, text=text, position=position)
    due = datetime(year, 9, 30, 12, 0, tzinfo=UTC)
    homeworks = [
        Homework.objects.create(
            course=cohort,
            slug=f"{cohort.slug}-hw{index + 1}",
            title=f"Homework {index + 1}",
            due_date=due + timedelta(days=index),
        )
        for index in range(homework_count)
    ]
    for index, module_title in enumerate(module_titles):
        Module.objects.create(
            cohort=cohort,
            position=index,
            slug=f"{index + 1:02d}-module",
            title=module_title,
            terminal_homework=homeworks[index],
        )
    for index in range(project_count):
        Project.objects.create(
            course=cohort,
            slug=f"{cohort.slug}-project{index + 1}",
            title=f"Project {index + 1}",
            submission_due_date=due + timedelta(days=30 + index),
            peer_review_due_date=due + timedelta(days=37 + index),
        )
    return cohort


def build_reviewed_catalog() -> dict[str, Cohort]:
    """Build the current dataset's shape: six course families, one row each.

    AI Dev Tools used to arrive as two rows -- ``ai-dev-tools`` (CMP's 2025
    cohort) and ``ai-dev-tools-zoomcamp`` (the repository sync's 2026 one) --
    until issue #308 merged them under the site's canonical
    ``ai-dev-tools-zoomcamp`` slug (the owner kept the "-zoomcamp" suffix as
    an SEO/trademark signal).  This fixture reflects the merged, current
    shape: one family with both cohorts.

    Returns the newest cohort of every family, keyed by family slug.
    """

    newest: dict[str, Cohort] = {}
    ai_dev_tools = make_family("ai-dev-tools-zoomcamp", "AI Dev Tools Zoomcamp")
    make_cohort(
        ai_dev_tools,
        2025,
        start_date=date(2025, 11, 27),
        homework_count=3,
        project_count=2,
    )
    newest["ai-dev-tools-zoomcamp"] = make_cohort(
        ai_dev_tools,
        2026,
        start_date=date(2026, 8, 31),
        # The homepage's featured panel shows the cohort an editor flagged.
        featured=True,
        homework_count=4,
        project_count=0,
        # The four modules of ``cohorts/2026`` in DataTalksClub/ai-dev-tools-zoomcamp, in
        # the cohort's own order.  The homepage's featured panel counts modules from the
        # database, so this dataset has to carry the curriculum it advertises.
        module_titles=(
            "AI-Native Developer Workflow",
            "Build and Ship an AI-Assisted Full-Stack App",
            "Test, Containerize, and Deploy an AI-Assisted App",
            "DevOps and Observability for AI-Built Apps",
        ),
        # The promo copy the featured panel prints, one build item per module in
        # the cohort's own order. It lives on the cohort now, so this dataset
        # carries it the way the production database does.
        delivery_format="Online",
        promo_summary=(
            "AI-native development: take a vague product idea through specification, build "
            "a working end-to-end application with AI assistance, then deploy and operate "
            "it with observability."
        ),
        build_items=(
            "a Django app built from a specification, with the AI tool of your choice",
            "a full-stack app with a frontend, a backend, an OpenAPI contract, "
            "and data persisted in SQLite",
            "the same app containerized, integration-tested, and deployed at a public URL",
            "an observability stack, an alert on real user impact, and an agent as first "
            "line of support",
        ),
    )
    for slug, title, newest_year, start in (
        ("de-zoomcamp", "Data Engineering Zoomcamp", 2026, date(2026, 1, 26)),
        ("llm-zoomcamp", "LLM Zoomcamp", 2026, date(2026, 6, 8)),
        ("ml-zoomcamp", "Machine Learning Zoomcamp", 2026, date(2026, 9, 14)),
        ("mlops-zoomcamp", "MLOps Zoomcamp", 2025, date(2025, 5, 19)),
        ("sma-zoomcamp", "Stock Markets Analytics Zoomcamp", 2025, date(2025, 6, 4)),
    ):
        family = make_family(slug, title)
        make_cohort(family, newest_year - 1, start_date=start.replace(year=start.year - 1))
        newest[slug] = make_cohort(
            family,
            newest_year,
            start_date=start,
            homework_count=5,
            project_count=2,
        )
    return newest
