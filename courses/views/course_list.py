from collections import defaultdict

from django.conf import settings
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from core.course_index_content import (
    cohort_dates_display,
)
from core.home_content import COURSE_FAMILIES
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
from courses.services.public_course_catalog import visible_course_list_queryset
from courses.services.registration_counts import (
    public_course_registration_count,
)
from courses.views.course_list_user_state import (
    attach_registration_campaigns,
    mark_enrolled_courses,
    mark_registered_courses,
)
from courses.views.site_project_gallery import optional_all_projects_url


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


# ``visible_course_list_queryset`` now lives in
# ``courses.services.public_course_catalog`` so the homepage can share this one selector
# without importing this view module, which itself imports ``core.home_content``.  It is
# still imported above, so callers that have always read it from here keep working.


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


def prepare_course_list_courses(
    user,
    *,
    prefetch_assignments: bool = True,
    include_user_state: bool = True,
):
    visible_courses = visible_course_list_queryset(prefetch_assignments=prefetch_assignments)
    courses = list(visible_courses)
    now = timezone.now()
    course_groups = split_courses_by_status(
        courses,
        now,
        include_assignments=prefetch_assignments,
    )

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
    from courses.registration_confirmation import user_unconfirmed_registrations

    return user_unconfirmed_registrations(user)


#: ``core.shared_public_cache`` name of the catalogue's public half.
COURSE_LIST_SHARED_NAME = "course-list"

#: Registration counts on the cards move with count-only writes, which never
#: bump the generation; this lifetime matches the anonymous page's count
#: freshness (``core.page_cache.COUNT_FRESHNESS_SECONDS``).
COURSE_LIST_SHARED_TTL_SECONDS = 300


def _course_list_bucket() -> str:
    # Course status (active / open registration / finished) follows the date.
    return timezone.localdate().isoformat()


def course_list_context(request):
    """The /courses context: a shared public catalogue plus the viewer's own state.

    The catalogue -- cohorts, family cards, counts, stats -- is identical for
    every viewer, so it is built once per generation in the shared public
    cache (a signed-in warm render used to spend 12 statements on it).  The
    only per-request state the page draws is the unconfirmed-registration
    banner; the catalogue cards carry no enrolled / registered marks (they
    render title, outcome and facts only), so those two snapshots are not
    loaded here.
    """

    from core.shared_public_cache import shared_public_value

    context, _courses = shared_public_value(
        COURSE_LIST_SHARED_NAME,
        public_course_list_context,
        bucket=_course_list_bucket(),
        ttl=COURSE_LIST_SHARED_TTL_SECONDS,
    )
    user = request.user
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
    )
    return reverse("course_list")


def public_course_list_context():
    """The viewer-independent half of /courses and the cohorts its cards carry."""

    course_groups = prepare_course_list_courses(None, include_user_state=False)
    attach_registration_campaigns(course_groups.courses)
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
    catalog_cards = course_catalog_cards(family_cards, family_order=catalog_family_order)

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
        "show_active_courses": True,
        "show_open_registration": True,
        "show_finished": True,
        "wrapped_year": wrapped_entry_year(),
    }
    return context, list(course_groups.courses)


def course_list(request):
    context = course_list_context(request)
    response = render(
        request,
        "courses/course_list.html",
        context,
    )
    return response
