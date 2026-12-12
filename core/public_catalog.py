"""Adapt DataTalks.Club's public course and event records to the catalog."""

from collections.abc import Iterator
from decimal import Decimal
from functools import partial
from html import unescape

from community_base.catalog.schema import CatalogEntry, CatalogPrice
from community_base.catalog.views import Catalog, catalog_urlpatterns
from community_base.events.models import Event
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from academy.presentation import program_pages
from content.catalogue import academy_pages
from courses.course_state import cohort_last_deadlines, family_course_state
from courses.services.course_catalog_cards import course_family_cards
from courses.services.registration_campaigns import (
    active_campaigns_for_cohorts,
    family_registration,
)
from courses.views.course_list import catalog_family_order, prepare_course_list_courses
from events.identity import canonical_detail_path
from events.lifecycle import PUBLISHED_STATUSES, UPCOMING, time_status
from events.qna_links import render_native_qna_links

_FREE = CatalogPrice(Decimal(0))


def _zoomcamps() -> Iterator[CatalogEntry]:
    groups = prepare_course_list_courses(None, prefetch_assignments=False, include_user_state=False)
    cards = course_family_cards(groups)
    campaigns = active_campaigns_for_cohorts(cohort for card in cards for cohort in card.cohorts)
    today = timezone.localdate()
    deadlines = cohort_last_deadlines(cohort.pk for card in cards for cohort in card.cohorts)
    for card in sorted(cards, key=lambda card: catalog_family_order(card.family.slug)):
        family = card.family
        url = reverse("course_family", args=[family.slug])
        registration = family_registration(family, editions=card.cohorts, campaigns=campaigns)
        state = family_course_state(
            card.cohorts, today, last_deadlines=deadlines, extra_cohort=registration.cohort
        )
        dated_cohort = state.cohort if state.has_dates and state.published else None
        format_cohort = dated_cohort or state.self_paced_cohort
        needs_approval = (dated_cohort or card.cohort).requires_registration_approval
        can_register = bool(registration.campaign or (dated_cohort and not needs_approval))
        yield CatalogEntry(
            id=family.slug,
            name=card.title,
            description=card.outcome or family.description or None,
            url=url,
            status=state.state,
            starts_at=dated_cohort.start_date if dated_cohort else None,
            ends_at=dated_cohort.end_date if dated_cohort else None,
            price=_FREE,
            format=(
                format_cohort.delivery_format or format_cohort.get_delivery_mode_display() or None
                if format_cohort
                else None
            ),
            registration_url=url if can_register else None,
        )


def courses() -> Iterator[CatalogEntry]:
    yield from _zoomcamps()
    for page in program_pages([page for page in academy_pages() if page["lang"] == "en"]):
        data = page["data"]
        program = data["program"]
        url = page["public_path"]
        yield CatalogEntry(
            id=f"academy-{program['slug']}",
            name=program["name"],
            description=data["hero"]["lead"] or None,
            url=url,
            status="waitlist",
            starts_at=data["schema"]["start_date"] or None,
            format=", ".join(data["schema"]["course_modes"]) or None,
            registration_url=f"{url}#signup-hero",
        )


def events(*, upcoming_only: bool = False) -> Iterator[CatalogEntry]:
    now = timezone.now()
    published = Event.objects.filter(
        status__in=PUBLISHED_STATUSES, public_id__isnull=False
    ).exclude(event_series__visibility="hidden")
    if upcoming_only:
        published = published.filter(start_datetime__gte=now).order_by("start_datetime", "pk")
    else:
        published = published.order_by("-start_datetime", "-pk")
    public_fields = published.only(
        "public_id",
        "slug",
        "title",
        "description",
        "description_html",
        "start_datetime",
        "end_datetime",
        "platform",
    )
    for event in public_fields.iterator():
        url = canonical_detail_path(event)
        status = time_status(event.start_datetime, event.end_datetime, now)
        description_html = render_native_qna_links(event.description_html or event.description)
        yield CatalogEntry(
            id=str(event.public_id),
            name=event.title,
            description=unescape(strip_tags(description_html)).strip() or None,
            starts_at=event.start_datetime,
            ends_at=event.end_datetime,
            format=event.get_platform_display(),
            status=status,
            url=url,
            registration_url=url if status == UPCOMING else None,
        )


urlpatterns = catalog_urlpatterns(
    Catalog(
        name="DataTalks.Club",
        description="Learn data and AI through free courses and community events.",
        courses=courses,
        events=events,
        upcoming_events=partial(events, upcoming_only=True),
        template_name="core/public_catalog.html",
    )
)
