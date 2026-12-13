from __future__ import annotations

import functools
from collections import defaultdict
from types import SimpleNamespace
from typing import Any

from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.shortcuts import render
from django.template import Context, Template
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.html import format_html_join
from django.utils.safestring import SafeString, mark_safe

from content.templatetags.social_cards import page_social_image
from core.course_index_content import (
    cohort_dates_display,
)
from core.home_content import COURSE_FAMILIES
from core.page_cache import COURSE_CATALOGUE_FAMILY, COURSES_FAMILY
from core.runtime_config import get_str_setting
from core.templatetags.illustrations import illustration_pair
from courses.models.cohort import Cohort, RegistrationCampaign
from courses.models.homework import Homework
from courses.models.project import Project
from courses.models.wrapped import WrappedStatistics

# The card-building half of this module -- grouping cohorts by state, one card per
# family, the honest ``CatalogCard.kind`` -- lives in
# ``courses.services.course_catalog_cards`` so the homepage's course band reads the
# same classification without importing this view module.
from courses.services.course_catalog_cards import (
    course_catalog_cards,
    course_family_cards,
    split_courses_by_status,
)
from courses.services.public_course_catalog import (
    visible_course_list_queryset,  # noqa: F401 -- re-exported for callers importing it from here.
)
from courses.services.registration_counts import (
    public_course_registration_count,
)
from courses.views.course_homepage import current_assignment_info
from courses.views.course_list_user_state import (
    CAMPAIGN_LIGHT_ONLY_FIELDS,
    attach_registration_campaigns,
    course_list_unconfirmed_registrations,
    mark_enrolled_courses,
    mark_registered_courses,
)
from courses.views.site_project_gallery import optional_all_projects_url

COHORT_LIST_ONLY_FIELDS: tuple[str, ...] = (
    "id",
    "slug",
    "course_id",
    "identifier",
    "year",
    "title",
    "curriculum_format",
    "delivery_mode",
    "delivery_format",
    "description",
    "outcome",
    "featured",
    "start_date",
    "end_date",
    "registration_url",
    "github_repo_url",
    "finished",
    "min_projects_to_pass",
    "requires_registration_approval",
    "visible",
    "course__id",
    "course__slug",
    "course__title",
    "course__description",
    "course__outcome",
    "course__catalog_level",
    "course__catalog_duration_weeks",
    "course__catalog_duration_from_cohort_dates",
    "course__github_repo_url",
    "course__visible",
)

_CAMPAIGN_COHORT_ONLY_FIELDS: tuple[str, ...] = (
    *CAMPAIGN_LIGHT_ONLY_FIELDS,
    "current_course__id",
    "current_course__slug",
    "current_course__course_id",
    "current_course__identifier",
    "current_course__year",
    "current_course__title",
    "current_course__delivery_mode",
    "current_course__delivery_format",
    "current_course__start_date",
    "current_course__end_date",
    "current_course__registration_url",
    "current_course__finished",
    "current_course__min_projects_to_pass",
    "current_course__requires_registration_approval",
    "current_course__visible",
    "current_course__course__id",
    "current_course__course__slug",
    "current_course__course__title",
    "current_course__course__visible",
)

_KNOWN_COURSE_ILLUSTRATION_SLUGS: frozenset[str] = frozenset(
    {
        "ai-dev-tools-zoomcamp",
        "de-zoomcamp",
        "ml-zoomcamp",
        "mlops-zoomcamp",
        "llm-zoomcamp",
        "sma-zoomcamp",
        "production-ai-agents-generative-media",
    }
)

_STEPS_TEMPLATE_SOURCE = """{% load steps %}{% steps %}
{% step title="Register" %}
  You can register any time during the cohort. We email you the schedule at the start.
{% endstep %}
{% step title="Watch the modules" %}
  Watch each module's pre-recorded videos any time. Plan for 10 to 15 hours a week.
{% endstep %}
{% step title="Submit homework" %}
  Each module has weekly homework. Submit on time for leaderboard points.
{% endstep %}
{% step title="Final project" %}
  Submit a final project that passes peer review, and review three other students' projects.
{% endstep %}
{% endsteps %}"""

_FAQ_TEMPLATE_SOURCE = (
    '{% load faq %}{% faq heading="Frequent questions" '
    'heading_id="courses-faq-heading" section_class="courses-faq shell-breakout" %}'
    '{% include "courses/_common_faq_items.html" %}'
    '{% faqitem question="What should I know beforehand?" %}'
    "Python and the command line. Comfort with both goes a long way, and "
    "each course page lists its exact prerequisites."
    "{% endfaqitem %}"
    '{% faqitem question="Which course should I start with?" %}'
    "Data Engineering Zoomcamp or Machine Learning Zoomcamp, if you are "
    "switching into data. Already shipping models? Try MLOps Zoomcamp or "
    "LLM Zoomcamp."
    "{% endfaqitem %}"
    "{% endfaq %}"
)


def catalog_family_order(family_slug: str) -> tuple[int, str]:
    """Sort the catalogue in the site's reviewed family order, unlisted ones after.

    Mirrors ``core.home_content``'s own ``_catalog_order``: the database decides which
    families exist, this only decides the order a reader sees them in, and a family
    the database holds that this table does not still renders, placed last.
    """

    for index, (listed_slug, _title) in enumerate(COURSE_FAMILIES):
        if listed_slug == family_slug:
            return (index, family_slug)
    return (len(COURSE_FAMILIES), family_slug)


def featured_course(active_courses):
    active_by_family_slug = {
        course.course.slug: course
        for course in active_courses
        if getattr(course, "course", None) is not None
    }
    for family_slug, _title in COURSE_FAMILIES:
        featured = active_by_family_slug.get(family_slug)
        if featured is not None:
            return featured

    for course in active_courses:
        title = course.title.lower()
        if not title.startswith("fake"):
            return course

    if active_courses:
        return active_courses[0]

    return None


def archive_year_sort_key(year):
    return (year == "Archive", year)


def course_archive_groups(archive_courses_by_year):
    archive_year_keys = archive_courses_by_year.keys()
    archive_years = sorted(
        archive_year_keys,
        key=archive_year_sort_key,
        reverse=True,
    )
    if "Archive" in archive_years:
        archive_years.remove("Archive")
        archive_years.append("Archive")

    archive_groups = []
    for year in archive_years:
        archive_group = {
            "year": year,
            "courses": archive_courses_by_year[year],
        }
        archive_groups.append(archive_group)
    return archive_groups


def course_home_stats(courses, active_courses, finished_courses):
    homework_count = 0
    project_count = 0
    for course in courses:
        homework_count += course.homework_count
        project_count += course.project_count

    active_course_count = len(active_courses)
    archive_course_count = len(finished_courses)
    return {
        "active_courses": active_course_count,
        "archive_courses": archive_course_count,
        "homeworks": homework_count,
        "projects": project_count,
    }


def other_active_courses(active_courses, featured_course):
    other_courses = []
    for course in active_courses:
        if course != featured_course:
            other_courses.append(course)
    return other_courses


def course_family_archive_groups(cards):
    archive_courses_by_year = defaultdict(list)
    for card in cards:
        archive_courses_by_year[card.cohort.home_year].append(card)
    return course_archive_groups(archive_courses_by_year)


def _load_light_cohorts() -> list[Cohort]:
    """Load visible cohorts with only catalogue fields and deduplicated family refs."""

    cohorts = list(
        Cohort.objects.filter(visible=True, course__visible=True)
        .select_related("course")
        .only(*COHORT_LIST_ONLY_FIELDS)
        .order_by("-id")
    )
    families_by_id: dict[Any, Any] = {}
    for cohort in cohorts:
        if cohort.course_id is not None:
            cohort.course = families_by_id.setdefault(cohort.course_id, cohort.course)
    return cohorts


def _attach_narrow_assignments(courses: list[Cohort], now) -> None:
    """Populate assignment counts and next/last summary without caching ORM prefetches."""

    if not courses:
        return
    cohort_ids = [course.id for course in courses]
    homeworks_by_cohort: dict[int, list[SimpleNamespace]] = defaultdict(list)
    for cohort_id, title, due_date in (
        Homework.objects.filter(course_id__in=cohort_ids)
        .order_by("id")
        .values_list("course_id", "title", "due_date")
    ):
        homeworks_by_cohort[cohort_id].append(SimpleNamespace(title=title, due_date=due_date))

    projects_by_cohort: dict[int, list[SimpleNamespace]] = defaultdict(list)
    for cohort_id, title, submission_due_date, peer_review_due_date in (
        Project.objects.filter(course_id__in=cohort_ids)
        .order_by("id")
        .values_list("course_id", "title", "submission_due_date", "peer_review_due_date")
    ):
        projects_by_cohort[cohort_id].append(
            SimpleNamespace(
                title=title,
                submission_due_date=submission_due_date,
                peer_review_due_date=peer_review_due_date,
            )
        )

    for course in courses:
        hw_rows = homeworks_by_cohort.get(course.id, [])
        proj_rows = projects_by_cohort.get(course.id, [])
        course.homework_count = len(hw_rows)  # type: ignore[attr-defined]
        course.project_count = len(proj_rows)  # type: ignore[attr-defined]
        (
            course.home_current_assignment_label,  # type: ignore[attr-defined]
            course.home_current_assignment,  # type: ignore[attr-defined]
        ) = current_assignment_info(
            course,
            now,
            homeworks=hw_rows,
            projects=proj_rows,
        )


def prepare_course_list_courses(
    user,
    *,
    prefetch_assignments: bool = True,
    include_user_state: bool = True,
):
    courses = _load_light_cohorts()
    now = timezone.now()
    course_groups = split_courses_by_status(
        courses,
        now,
        include_assignments=False,
    )
    if prefetch_assignments:
        _attach_narrow_assignments(course_groups.courses, now)
    else:
        for course in course_groups.courses:
            course.homework_count = 0
            course.project_count = 0

    if include_user_state:
        mark_enrolled_courses(course_groups.courses, user)
        attach_registration_campaigns(course_groups.courses)
        mark_registered_courses(course_groups.courses, user)

    return course_groups


def registered_learner_count(course):
    """Read the accepted public registration count, or None when there is none.

    The count is the same governed figure the registration page publishes; it fails
    closed to None, and the card then simply omits the line.
    """

    campaign = getattr(course, "registration_campaign", None)
    if campaign is None:
        return None

    public_count = public_course_registration_count(campaign)
    if public_count is None:
        return None

    return public_count.count


def batch_registered_learner_counts(courses) -> None:
    """Attach ``index_registered`` to every open-registration cohort in one query.

    The per-course helper above costs one ``COUNT`` per open cohort on every
    cold build; with one shared catalogue build per generation that is N
    round trips for N open cohorts.  This batches the baseline-free majority
    (no backfill baseline, or a baseline recorded for another edition) into a
    single grouped ``COUNT``; the rare baseline-with-cutover cohort keeps its
    own exact helper so its figure never drifts from the registration page.
    """

    targets = []
    for course in courses:
        campaign = getattr(course, "registration_campaign", None)
        if campaign is None or campaign.current_course_id is None:
            course.index_registered = None
            continue
        if (
            campaign.registration_baseline_cohort_id == course.id
            and campaign.registration_baseline_count
        ):
            course.index_registered = registered_learner_count(course)
            continue
        targets.append(course)
    if not targets:
        return
    from django.db.models import Count, Q

    from courses.models.cohort import CourseRegistration

    wanted = Q()
    for course in targets:
        campaign = course.registration_campaign
        wanted |= Q(campaign_id=campaign.pk, course_id=course.id)
    rows = CourseRegistration.objects.filter(wanted).values("course_id").annotate(n=Count("id"))
    counts = {row["course_id"]: row["n"] for row in rows}
    for course in targets:
        course.index_registered = counts.get(course.id, 0)


def add_course_index_info(course, today) -> None:
    """Attach the facts the design system courses index shows for one course."""

    course.index_dates = cohort_dates_display(
        course.start_date,
        course.end_date,
    )
    if course.home_duration_label == "TBA":
        course.index_length = ""
    else:
        course.index_length = course.home_duration_label
    course.index_when = course_when_display(
        course.index_dates,
        course.index_length,
    )


def course_when_display(dates, length):
    """Join the run's dates and its length, keeping whichever of the two exists."""

    parts = []
    if dates:
        parts.append(dates)
    if length:
        parts.append(length)
    return " · ".join(parts)


# The year the Wrapped entry point shipped with, and the year it keeps pointing
# at while no wrapped has been published yet.
WRAPPED_ENTRY_FALLBACK_YEAR = 2025


def wrapped_entry_year():
    """Return the year the courses index links its Wrapped entry point at.

    The courses index is the site's only route into Wrapped, so the year follows
    the published data rather than a constant in the template: the newest year an
    editor has made visible.  With nothing published the link keeps the year the
    entry point shipped with, which is where the page pointed before.  Nothing is
    read while SHOW_WRAPPED is off, and the template renders no entry point
    without a year.
    """

    if not settings.SHOW_WRAPPED:
        return None

    published_years = WrappedStatistics.objects.filter(is_visible=True)
    published_year = published_years.order_by("-year").values_list("year", flat=True).first()
    if published_year is None:
        return WRAPPED_ENTRY_FALLBACK_YEAR
    return published_year


def hero_collage_cards(active_family_cards, open_registration_family_cards):
    """Pair up to four real family titles with the hero's decorative artwork."""

    titles_by_slug = {}
    for card in [*active_family_cards, *open_registration_family_cards]:
        titles_by_slug.setdefault(card.family.slug, card.title)

    ordered_families = []
    for family_slug, _title in COURSE_FAMILIES:
        title = titles_by_slug.pop(family_slug, None)
        if title:
            ordered_families.append((family_slug, title))
    ordered_families.extend(titles_by_slug.items())

    return [
        {
            "title": title,
            "family_slug": family_slug,
        }
        for family_slug, title in ordered_families[:4]
    ]


def _unconfirmed_registrations(user):
    return course_list_unconfirmed_registrations(user)


def _optional_reverse(viewname: str, args: tuple[Any, ...] = ()) -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return ""


def _course_family_path(family_slug: str, courses_root: str = "/courses") -> str:
    return f"{courses_root}/{family_slug}"


def _staticfiles_cache_key() -> tuple[int, str]:
    wrapped = getattr(staticfiles_storage, "_wrapped", None)
    if wrapped is None or wrapped is getattr(staticfiles_storage, "_empty", None):
        setup = getattr(staticfiles_storage, "_setup", None)
        if callable(setup):
            setup()
            wrapped = getattr(staticfiles_storage, "_wrapped", None)
    return (id(wrapped), str(getattr(settings, "STATIC_URL", "/static/")))


@functools.lru_cache(maxsize=64)
def _cached_course_illustration(
    _storage_key: tuple[int, str],
    family_slug: str,
    sizes: str,
    loading: str,
) -> SafeString:
    stem = (
        f"course-{family_slug}"
        if family_slug in _KNOWN_COURSE_ILLUSTRATION_SLUGS
        else "course-learning"
    )
    return mark_safe(  # noqa: S308 -- format_html output from illustration_pair
        illustration_pair(
            stem,
            width=1254,
            height=1254,
            sizes=sizes,
            loading=loading,
        )
    )


@functools.lru_cache(maxsize=8)
def _cached_projects_illustration(_storage_key: tuple[int, str]) -> SafeString:
    return mark_safe(  # noqa: S308 -- format_html output from illustration_pair
        illustration_pair(
            "home-step-3",
            width=957,
            height=532,
            sizes="(max-width: 47.99rem) calc(100vw - 2rem), 416px",
            loading="lazy",
            extra_class="doodle-shipping",
        )
    )


@functools.lru_cache(maxsize=1)
def _cached_courses_social_card() -> str:
    return page_social_image("courses")


@functools.lru_cache(maxsize=1)
def _cached_course_list_steps() -> SafeString:
    return mark_safe(Template(_STEPS_TEMPLATE_SOURCE).render(Context({})))  # noqa: S308


@functools.lru_cache(maxsize=8)
def _cached_course_list_faq(page_url: str, _slack_url: str) -> SafeString:
    return mark_safe(  # noqa: S308
        Template(_FAQ_TEMPLATE_SOURCE).render(Context({"faq_page_url": page_url}))
    )


def _attach_card_paths(context: dict[str, Any]) -> None:
    courses_root = context.get("courses_root") or "/courses"
    context["hero_collage"] = [
        {
            **item,
            "family_url": _course_family_path(item["family_slug"], courses_root),
        }
        for item in context.get("hero_collage", ())
    ]
    for entry in context.get("catalog_cards", ()):
        object.__setattr__(
            entry,
            "family_url",
            _course_family_path(entry.family.slug, courses_root),
        )


def _attach_render_fragments(request, context: dict[str, Any]) -> None:
    storage_key = _staticfiles_cache_key()
    courses_root = context.get("courses_root") or "/courses"
    context["hero_collage"] = [
        {
            **item,
            "family_url": item.get("family_url")
            or _course_family_path(item["family_slug"], courses_root),
            "illustration_html": _cached_course_illustration(
                storage_key,
                item["family_slug"],
                "210px",
                "eager",
            ),
        }
        for item in context.get("hero_collage", ())
    ]
    for entry in context.get("catalog_cards", ()):
        family_slug = entry.family.slug
        if not getattr(entry, "family_url", None):
            object.__setattr__(
                entry,
                "family_url",
                _course_family_path(family_slug, courses_root),
            )
        object.__setattr__(
            entry,
            "illustration_html",
            _cached_course_illustration(
                storage_key,
                family_slug,
                "(max-width: 35.99rem) 72px, 96px",
                "lazy",
            ),
        )
        facts = entry.facts
        object.__setattr__(
            entry,
            "facts_html",
            format_html_join("", "<span>{}</span>", ((fact,) for fact in facts)) if facts else "",
        )
    if context.get("all_projects_url"):
        context["projects_illustration_html"] = _cached_projects_illustration(storage_key)
    context["courses_social_card"] = _cached_courses_social_card()
    context["courses_steps_html"] = _cached_course_list_steps()
    slack_url = context.get("slack_url") or _optional_reverse("slack") or "/slack"
    context["slack_url"] = slack_url
    canonical_origin = get_str_setting("site.origin.canonical")
    page_path = getattr(request, "path", "/courses") or "/courses"
    context["courses_faq_html"] = _cached_course_list_faq(
        f"{canonical_origin}{page_path}",
        slack_url,
    )


def _load_light_active_campaigns(
    cohorts_by_id: dict[int, Cohort],
) -> list[RegistrationCampaign]:
    campaigns = list(
        RegistrationCampaign.objects.filter(is_active=True)
        .select_related("current_course", "current_course__course")
        .only(*_CAMPAIGN_COHORT_ONLY_FIELDS)
        .order_by("id")
    )
    for campaign in campaigns:
        if campaign.current_course_id is not None and campaign.current_course_id in cohorts_by_id:
            campaign.current_course = cohorts_by_id[campaign.current_course_id]
    return campaigns


def _build_catalog_cards_with_campaigns(
    family_cards,
    active_campaigns: list[RegistrationCampaign],
):
    """Run ``course_catalog_cards`` using ``active_campaigns`` without extra cache/DB reads.

    ``course_catalog_cards`` calls ``active_campaigns_for_cohorts``, which inside a
    request otherwise fetches and records the separate ``all-active-campaigns``
    shared value onto ``/courses``'s prefetch manifest.  Binding our already-read
    lightweight list into the request memo for the duration of the build avoids
    both the duplicate ``RegistrationCampaign`` query and the extra manifest key.
    """

    from core.request_cache import bind_request_memo, current_memo, reset_request_memo

    memo = current_memo()
    if memo is None:
        token = bind_request_memo()
        try:
            inner_memo = current_memo()
            if inner_memo is not None:
                inner_memo["courses.all_active_campaigns"] = active_campaigns
            return course_catalog_cards(family_cards, family_order=catalog_family_order)
        finally:
            reset_request_memo(token)

    had_existing = "courses.all_active_campaigns" in memo
    previous = memo.get("courses.all_active_campaigns")
    memo["courses.all_active_campaigns"] = active_campaigns
    try:
        return course_catalog_cards(family_cards, family_order=catalog_family_order)
    finally:
        if had_existing:
            memo["courses.all_active_campaigns"] = previous
        else:
            memo.pop("courses.all_active_campaigns", None)


#: ``core.shared_public_cache`` name of the catalogue's public half.
COURSE_LIST_SHARED_NAME = "course-list"
COURSE_LIST_SHARED_FAMILIES = (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY)

#: Registration counts on the cards move with count-only writes, which never
#: bump the generation; this lifetime matches the anonymous page's count
#: freshness (``core.page_cache.COUNT_FRESHNESS_SECONDS``).
COURSE_LIST_SHARED_TTL_SECONDS = 300


def _course_list_bucket() -> str:
    # Course status follows the date; include SHOW_WRAPPED so flag overrides do not collide.
    day = timezone.localdate().isoformat()
    return f"{day}:w1" if settings.SHOW_WRAPPED else day


def course_list_context(request):
    """The /courses context: a shared public catalogue plus the viewer's own state.

    The catalogue -- cohorts, family cards, counts, stats -- is identical for
    every viewer, so it is built once per generation in the shared public
    cache.  The per-user cohort marks and the unconfirmed-registration banner
    read from ``learner_state`` when warm, or a compact 2-query viewer state
    keyed by the same stamps so a render never pays a 10-query cold build.
    """

    from core.shared_public_cache import shared_public_value

    shared_context, courses = shared_public_value(
        COURSE_LIST_SHARED_NAME,
        public_course_list_context,
        bucket=_course_list_bucket(),
        ttl=COURSE_LIST_SHARED_TTL_SECONDS,
        families=COURSE_LIST_SHARED_FAMILIES,
    )
    context = dict(shared_context)
    _attach_card_paths(context)
    user = request.user
    mark_enrolled_courses(courses, user)
    mark_registered_courses(courses, user)
    # Registrations still waiting for their confirm link (CMP 972b661).
    context["unconfirmed_registrations"] = _unconfirmed_registrations(user)
    return context


def refresh_course_list_public_entry() -> str:
    """Rebuild the catalogue's shared public half; return the page path.

    Run by the background refresher (``core.public_page_refresh``) so neither
    a signed-in request nor an anonymous miss pays the cold build.
    """

    from core.shared_public_cache import store_shared_public_value

    store_shared_public_value(
        COURSE_LIST_SHARED_NAME,
        public_course_list_context,
        bucket=_course_list_bucket(),
        ttl=COURSE_LIST_SHARED_TTL_SECONDS,
        families=COURSE_LIST_SHARED_FAMILIES,
    )
    return reverse("course_list")


def public_course_list_context():
    """The viewer-independent half of /courses and the cohorts its cards carry."""

    course_groups = prepare_course_list_courses(None, include_user_state=False)
    cohorts_by_id = {course.id: course for course in course_groups.courses}
    active_campaigns = _load_light_active_campaigns(cohorts_by_id)
    attach_registration_campaigns(course_groups.courses, campaigns=active_campaigns)
    today = timezone.localdate()
    for course in course_groups.courses:
        add_course_index_info(course, today)
    batch_registered_learner_counts(course_groups.open_registration_courses)

    family_cards = course_family_cards(course_groups)
    active_family_cards = [card for card in family_cards if card.status == "active"]
    open_registration_family_cards = [
        card for card in family_cards if card.status == "open_registration"
    ]
    finished_family_cards = [card for card in family_cards if card.status == "finished"]

    selected_featured_course = featured_course([card.cohort for card in active_family_cards])
    selected_featured_card = next(
        (card for card in active_family_cards if card.cohort == selected_featured_course),
        None,
    )
    secondary_active_courses = other_active_courses(
        [card.cohort for card in active_family_cards],
        selected_featured_course,
    )
    secondary_active_family_cards = [
        card for card in active_family_cards if card is not selected_featured_card
    ]
    displayed_active_family_cards = secondary_active_family_cards
    if selected_featured_card is not None:
        displayed_active_family_cards = [
            selected_featured_card,
            *secondary_active_family_cards,
        ]
    archive_groups = course_family_archive_groups(finished_family_cards)
    home_stats = course_home_stats(
        course_groups.courses,
        course_groups.active_courses,
        course_groups.finished_courses,
    )
    # The single catalogue list the page renders: one card per family, in the site's
    # reviewed order, each carrying the honest state (`CatalogCard.kind`) the owner asked
    # for instead of a "running now" / "self-paced" section split.
    catalog_cards = _build_catalog_cards_with_campaigns(family_cards, active_campaigns)
    courses_root = (_optional_reverse("course_list") or "/courses").rstrip("/") or "/courses"
    wrapped_year = wrapped_entry_year()
    wrapped_url = _optional_reverse("wrapped", (wrapped_year,)) if wrapped_year else ""
    wrapped_button_label = f"View your {wrapped_year} wrapped →" if wrapped_year else ""

    context = {
        # Keep the cohort lists available to existing context consumers while
        # the page itself renders `catalog_cards` below.
        "active_courses": [card.cohort for card in displayed_active_family_cards],
        "open_registration_courses": [card.cohort for card in open_registration_family_cards],
        "archive_groups": archive_groups,
        "featured_course": selected_featured_course,
        "finished_courses": [card.cohort for card in finished_family_cards],
        "other_active_courses": secondary_active_courses,
        "course_family_cards": family_cards,
        "active_course_cards": displayed_active_family_cards,
        "open_registration_course_cards": open_registration_family_cards,
        "finished_course_cards": finished_family_cards,
        "featured_course_card": selected_featured_card,
        "catalog_cards": catalog_cards,
        "home_stats": home_stats,
        "hero_collage": hero_collage_cards(
            displayed_active_family_cards,
            open_registration_family_cards,
        ),
        "all_projects_url": optional_all_projects_url(),
        "courses_root": courses_root,
        "slack_url": _optional_reverse("slack") or "/slack",
        "show_active_courses": True,
        "show_open_registration": True,
        "show_finished": True,
        "wrapped_year": wrapped_year,
        "wrapped_url": wrapped_url,
        "wrapped_button_label": wrapped_button_label,
    }
    return context, list(course_groups.courses)


def course_list(request):
    context = course_list_context(request)
    _attach_render_fragments(request, context)
    response = render(
        request,
        "courses/course_list.html",
        context,
    )
    return response
