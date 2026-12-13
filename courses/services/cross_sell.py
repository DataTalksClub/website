"""Suggest other courses after a registration (cross-sell).

The relevance rule is documented in ``_docs/runbooks/cross-sell.md``. In
short, a candidate is an active campaign that is not excluded, does not
promote the registered cohort or another cohort of the same course family,
whose cohort (if it has one yet) is visible and not finished, and that the
visitor has not registered for or enrolled in. Curated
``RegistrationCampaign.suggested_campaigns`` come first, then every other
candidate; each group is ordered by cohort start date (soonest first, no
date last) and then by slug, and the first ``CROSS_SELL_MAX_SUGGESTIONS``
win.

The registered state of the course page lists them as links ("Also open
for registration"); the confirmation email lists them too.  One-click
registrations made by the old success panel (``source="xsell"``,
``referred_by``) still exist, so ``cascade_confirmation`` and
``follow_email_fix`` keep serving them.
"""

from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.shared_public_cache import COURSE_FAMILIES, shared_public_value
from core.ttl_cache import MonotonicTTLCache
from course_management.mail_payloads import normalized_email, normalized_user_email
from course_management.observability import record_event
from courses.models.cohort import CourseRegistration, Enrollment, RegistrationCampaign

SOURCE_ONE_CLICK = "xsell"
SOURCE_LINK = "xsell-link"
SOURCE_EMAIL = "xsell-email"
LINK_SOURCES = {"xsell": SOURCE_LINK, "xsell-email": SOURCE_EMAIL}
SESSION_SOURCE_KEY = "cross_sell_source"


@dataclass(frozen=True)
class Suggestion:
    campaign: RegistrationCampaign
    one_click: bool
    url: str
    description: str

    @property
    def cohort(self):
        return self.campaign.current_course

    @property
    def start_date(self):
        cohort = self.cohort
        return cohort.start_date if cohort is not None else None


def max_suggestions() -> int:
    return int(getattr(settings, "CROSS_SELL_MAX_SUGGESTIONS", 3))


def excluded_slugs() -> set[str]:
    return set(getattr(settings, "CROSS_SELL_EXCLUDED_CAMPAIGNS", []) or [])


def needs_application(campaign: RegistrationCampaign) -> bool:
    """Application-style campaigns need answers and consent: link only."""

    cohort = campaign.current_course
    return bool(
        campaign.requires_approval or (cohort is not None and cohort.requires_registration_approval)
    )


def suggestion_url(campaign: RegistrationCampaign, source_campaign, src="xsell") -> str:
    path = reverse("registration_campaign", kwargs={"campaign_slug": campaign.slug})
    query = urlencode({"src": src, "from": source_campaign.slug})
    return f"{path}?{query}"


def _description(campaign: RegistrationCampaign) -> str:
    cohort = campaign.current_course
    if cohort is None:
        return campaign.meta_description or ""
    text = cohort.promo_summary or cohort.course.outcome or cohort.course.description or ""
    return text.strip().splitlines()[0] if text.strip() else ""


def _sort_key(campaign: RegistrationCampaign):
    cohort = campaign.current_course
    start = cohort.start_date if cohort is not None else None
    return (start is None, start or date.max, campaign.slug)


def _taken_campaign_ids(user, email: str) -> tuple[set[int], set[int]]:
    """Campaigns already registered for, and cohorts already enrolled in."""

    email_normalized = normalized_email(email)
    if user is not None and user.is_authenticated:
        from courses.services.learner_state import learner_value_active

        if learner_value_active():
            from courses.services.learner_state import (
                learner_enrollments,
                learner_registrations,
            )

            user_email = normalized_user_email(user)
            if not email_normalized or email_normalized == user_email:
                registered = {reg.campaign_id for reg in learner_registrations(user)}
                enrolled = {enr.course_id for enr in learner_enrollments(user)}
                return registered, enrolled
        else:
            from courses.services.viewer_state import viewer_enrollments, viewer_registrations

            user_email = normalized_user_email(user)
            if not email_normalized or email_normalized == user_email:
                registered = {reg.campaign_id for reg in viewer_registrations(user)}
                enrolled = {enr.course_id for enr in viewer_enrollments(user)}
                return registered, enrolled

    identity = Q(pk__in=[])
    if email_normalized:
        identity |= Q(email_normalized=email_normalized)
    if user is not None and user.is_authenticated:
        identity |= Q(user=user)
        user_email = normalized_user_email(user)
        if user_email:
            identity |= Q(email_normalized=user_email)
    registered = set(
        CourseRegistration.objects.filter(identity).values_list("campaign_id", flat=True)
    )
    enrolled = set()
    if user is not None and user.is_authenticated:
        enrolled = set(Enrollment.objects.filter(student=user).values_list("course_id", flat=True))
    return registered, enrolled


def _eligible(campaign, source_campaign, registered, enrolled, excluded) -> bool:
    if campaign.pk == source_campaign.pk or campaign.pk in registered:
        return False
    if campaign.exclude_from_suggestions or campaign.slug in excluded:
        return False
    cohort = campaign.current_course
    source_cohort = source_campaign.current_course
    if cohort is None:
        return True
    if cohort.finished or not cohort.visible or not cohort.course.visible:
        return False
    if cohort.pk in enrolled:
        return False
    if source_cohort is not None and cohort.course_id == source_cohort.course_id:
        return False
    return True


_CROSS_SELL_CANDIDATES_CACHE: MonotonicTTLCache[tuple[str, ...], list[RegistrationCampaign]] = (
    MonotonicTTLCache(
        ttl_seconds=60.0,
        invalidated_by_labels=frozenset(
            {"courses.registrationcampaign", "courses.cohort", "courses.course"}
        ),
    )
)


def _savepoint_scope() -> tuple[str, ...]:
    from django.db import connection

    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


def _active_campaign_candidates() -> list[RegistrationCampaign]:
    from core.request_cache import current_memo
    from courses.services.registration_campaigns import _all_active_campaigns

    if current_memo() is not None:
        # Inside a request the page has already loaded every active campaign
        # (same filter and joins); reuse that list instead of a second query.
        return sorted(_all_active_campaigns(), key=lambda campaign: campaign.slug)
    return _CROSS_SELL_CANDIDATES_CACHE.get_or_compute(
        _savepoint_scope(),
        lambda: list(
            RegistrationCampaign.objects.filter(is_active=True)
            .select_related("current_course", "current_course__course")
            .order_by("slug")
        ),
    )


def _curated_campaign_ids(source_campaign: RegistrationCampaign) -> set[int]:
    # The source campaign is fixed by the page. Read these public IDs in the
    # same manifest batch as the active campaigns and the family context.
    return shared_public_value(
        "cross-sell-curated-campaign-ids",
        lambda: set(source_campaign.suggested_campaigns.values_list("pk", flat=True)),
        parts=(source_campaign.pk,),
        families=COURSE_FAMILIES,
        own_generation=COURSE_FAMILIES,
        ttl=60,
    )


def suggestions(source_campaign, user=None, email: str = "", limit: int | None = None):
    """Up to ``limit`` :class:`Suggestion` rows for a registration page."""

    limit = max_suggestions() if limit is None else limit
    if limit <= 0 or source_campaign is None:
        return []
    registered, enrolled = _taken_campaign_ids(user, email)
    excluded = excluded_slugs()
    candidates = _active_campaign_candidates()
    curated_ids = _curated_campaign_ids(source_campaign)
    eligible = [
        campaign
        for campaign in candidates
        if _eligible(campaign, source_campaign, registered, enrolled, excluded)
    ]
    curated = sorted((c for c in eligible if c.pk in curated_ids), key=_sort_key)
    fallback = sorted((c for c in eligible if c.pk not in curated_ids), key=_sort_key)
    chosen = (curated + fallback)[:limit]
    return [
        Suggestion(
            campaign=campaign,
            one_click=not needs_application(campaign),
            url=suggestion_url(campaign, source_campaign),
            description=_description(campaign),
        )
        for campaign in chosen
    ]


def record_impression(request, source_campaign, items) -> None:
    if not items:
        return
    record_event(
        "cross_sell.impression",
        request=request,
        user=getattr(request, "user", None),
        properties={
            "from_campaign": source_campaign.slug,
            "suggested": ",".join(item.campaign.slug for item in items),
        },
    )


def remember_click(request, campaign) -> None:
    """A visit from a suggestion link: count the click, keep its source."""

    src = request.GET.get("src", "")
    source = LINK_SOURCES.get(src)
    if source is None:
        return
    from_slug = request.GET.get("from", "")[:64]
    key = str(campaign.pk)
    pending = request.session.get(SESSION_SOURCE_KEY) or {}
    if pending.get(key) != source:
        updated = dict(pending)
        updated[key] = source
        request.session[SESSION_SOURCE_KEY] = updated
    record_event(
        "cross_sell.click",
        request=request,
        user=getattr(request, "user", None),
        properties={"campaign": campaign.slug, "from_campaign": from_slug, "source": source},
    )


def peek_link_source(request, campaign) -> str:
    """The remembered suggestion-link source, left in the session."""

    return (request.session.get(SESSION_SOURCE_KEY) or {}).get(str(campaign.pk), "")


def pop_link_source(request, campaign) -> str:
    pending = request.session.get(SESSION_SOURCE_KEY) or {}
    key = str(campaign.pk)
    if key not in pending:
        return ""
    updated = dict(pending)
    source = updated.pop(key, "")
    if source:
        request.session[SESSION_SOURCE_KEY] = updated
    return source


def cascade_confirmation(registration, now=None) -> int:
    """Confirm the one-click registrations a just-confirmed source made."""

    from courses.services.learner_state import bump_learner_state

    now = now or timezone.now()
    updated = CourseRegistration.objects.filter(
        referred_by=registration,
        email_normalized=registration.email_normalized,
        email_confirmed=False,
    ).update(email_confirmed=True, email_confirmation_confirmed_at=now)
    if updated:
        # A queryset UPDATE sends no post_save: bump the confirmed rows'
        # learners (and the shared email stamp) explicitly.  Only on a real
        # flip, so the empty cascade costs no extra read.
        affected = list(
            CourseRegistration.objects.filter(
                referred_by=registration,
                email_normalized=registration.email_normalized,
                email_confirmation_confirmed_at=now,
            ).values_list("user_id", flat=True)
        )
        bump_learner_state(user_ids=affected, emails=[registration.email_normalized])
    return updated


def email_suggestions_markdown(registration) -> str:
    """The confirmation email's "You might also like" block (may be empty)."""

    from course_management.public_urls import public_url

    items = suggestions(
        registration.campaign,
        user=registration.user,
        email=registration.email_normalized,
    )
    if not items:
        return ""
    lines = ["You might also like:", ""]
    for item in items:
        url = public_url(suggestion_url(item.campaign, registration.campaign, src="xsell-email"))
        when = ""
        if item.start_date:
            when = f" (starts {item.start_date:%B} {item.start_date.day}, {item.start_date.year})"
        lines.append(f"- [{item.campaign.title}]({url}){when}")
    return "\n".join(lines)


def follow_email_fix(registration) -> None:
    """Move unconfirmed one-click registrations to a corrected address.

    A copy that would collide with an existing registration for the new
    address is dropped: that address is already registered there.
    """

    children = CourseRegistration.objects.filter(
        referred_by=registration,
        email_confirmed=False,
    ).exclude(email_normalized=registration.email_normalized)
    for child in children:
        child.email = registration.email
        try:
            with transaction.atomic():
                child.save(update_fields=["email", "email_normalized"])
        except IntegrityError:
            child.delete()
