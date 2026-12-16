"""The onboarding engine's business steps (issue #670, workstream W2a).

One entrance for every signup:

1. ``start_intent`` stores the requested action, its handler-validated
   context, the questionnaire's profile details (a short bio and optional
   links, intake 2955fb98) and the explicit newsletter consent.
   A signed-in member whose account address is verified completes at once;
   anyone else gets one verification email (``onboarding-verify``).
2. The emailed link opens a page with one button (a GET changes nothing, so
   mail scanners confirm nobody).  Its POST calls ``complete_intent``: the
   address is proven, the account is resolved or created the way the course
   and survey sign-ups do it (``accounts.services.confirmed_accounts``), the
   profile details move to the account's profile, a ticked newsletter box
   becomes confirmed consent, and the action's handler runs.
3. Exactly one follow-up email confirms the action and carries the **Join
   DataTalks.Club Slack** button, which opens the DTC request page and never
   approves anything: ``onboarding-completed`` for the Slack request and a
   worksheet, or the domain's own confirmation (an event's or a course's
   "you're registered", the newsletter's Relay welcome) when the handler
   says so (``CompletionResult.followup``).  A proven click first confirms
   the address for every first touch (``courses.services.email_verification``),
   so the event, course and worksheet services register it at once.

A confirmation that creates a new account signs the clicking browser in, the
same as ``PendingCourseRegistration`` (accepted in the #670 tester review); an
existing account is never signed in by the link, and a signed-out start never
overwrites the profile details an existing account already saved.

Completion is idempotent: the intent row is locked, a completed intent
returns what the first completion made, and both emails carry idempotency
keys derived from the intent.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache, partial
from threading import BoundedSemaphore
from typing import TYPE_CHECKING, Any, Literal

from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, router, transaction
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Lower, Upper
from django.db.models.lookups import Exact
from django.urls import reverse
from django.utils import timezone

from accounts.services import newsletter_consent
from accounts.services.email_verification import is_account_email_verified
from core.ttl_cache import MonotonicTTLCache
from course_management.package_mail import mail_idempotency_key

from . import pg_writes
from .jobs import MailPolicy, mail_policy, queue_mail
from .models import PendingIntent
from .partners import PARTNER_CODE_KEY, clean_partner_code, run_partner_hooks
from .registry import ActionHandler, CompletionResult, get_handler

if TYPE_CHECKING:
    from courses.models.learner_profile import LearnerProfile

logger = logging.getLogger(__name__)

INTENT_TTL = timedelta(days=7)
MAX_SENDS = 5
RESEND_COOLDOWN = timedelta(seconds=60)
#: An expired link still offers a resend for this long; after it the
#: unconfirmed answers (personal data nobody can use) are deleted.
PURGE_AFTER = timedelta(days=30)
#: At most this many distinct requests mail one address per day, so varying
#: the context (a partner code, say) cannot flood someone else's inbox.
DAILY_ADDRESS_INTENTS = 5
VERIFY_PURPOSE = "onboarding-verify"
FOLLOWUP_PURPOSE = "onboarding-completed"
NEWSLETTER_SOURCE = "onboarding"

SENT = "sent"
COOLDOWN = "cooldown"
LIMIT = "limit"
DONE = "done"


class IntentError(Exception):
    """A confirmation that cannot complete; ``code`` names the page state."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Completion:
    intent: PendingIntent
    user: Any
    created_account: bool
    already_done: bool
    session_folded: bool = False

    @property
    def result(self) -> CompletionResult:
        return CompletionResult(url=self.intent.result_url, message=self.intent.result_message)


@dataclass(frozen=True)
class StartResult:
    intent: PendingIntent
    confirmation_queued: bool = False
    session_folded: bool = False


def normalized(email: str) -> str:
    return (email or "").strip().lower()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def site_url() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def slack_request_url() -> str:
    """The DTC Slack request page; never a Slack URL."""

    return f"{site_url()}{reverse('slack-access:application')}"


def slack_join_url() -> str:
    """The Join Slack section of /slack, where a person without a request starts."""

    from .slack_join import join_url  # it reads this module's intent services

    return f"{site_url()}{join_url()}"


# ---- the questionnaire ----------------------------------------------------


@dataclass(frozen=True)
class MemberState:
    """What the questionnaire and a submit ask about a signed-in member, in one read."""

    email_verified: bool
    address_confirmed: bool
    profile: LearnerProfile | None = None
    #: Whether any provider account is linked: the newsletter opt-in's
    #: ``already_confirmed`` read, answered by the same SELECT (intake
    #: 28d500c6) instead of a second primary round trip inside the
    #: registration transaction.
    has_social: bool = False
    has_enrollments: bool = False
    has_public_enrollments: bool = False
    has_user_registrations: bool = True
    has_email_registrations: bool = True
    has_slack_application: bool = False
    has_completed_slack_intent: bool = False
    slack_application_state: str | None = None
    in_slack: bool | None = None
    asks_slack_newsletter: bool = False
    asks_newsletter: bool | None = None
    course_campaign: str = ""
    has_campaign_registration: bool = True

    @property
    def has_bio(self) -> bool:
        return self.profile is not None and bool((self.profile.about_me or "").strip())

    @property
    def can_reuse(self) -> bool:
        """The profile step is done, so a signup skips it: a saved bio and a verified address."""

        return self.email_verified and self.has_bio

    def email_signup_confirmed(self, user: Any) -> bool:
        """Whether ``user`` is a password account whose address is already verified."""

        return bool(
            self.email_verified
            and user is not None
            and user.has_usable_password()
            and not self.has_social
        )


_MEMBER_STATE_ATTR = "_onboarding_member_state"
_NO_MEMBER = MemberState(email_verified=False, address_confirmed=False)


def action_post_user_queryset(
    users: Any, *, campaign: str, newsletter_offer: bool, verify_mail: bool = False
) -> Any:
    """Fetch action preflight fields with the authenticated user's own row."""

    users = users.annotate(**_action_post_annotations(campaign, newsletter_offer))
    if verify_mail and pg_writes.is_postgres():
        from core.mail_preflight import mail_annotations

        users = users.annotate(**mail_annotations(VERIFY_PURPOSE))
        if campaign:
            from course_management.observability.events import schema_annotations

            from .handlers.course import verification_offers

            users = users.annotate(
                _ob_offer=Subquery(verification_offers(campaign).values("_offer")[:1])
            )
            # A confirmed member needs the full campaign, including the
            # hosting family and signup events. Keep that read conditional
            # so a verification email still needs only the small offer.
            users = users.annotate(
                **schema_annotations(),
                _ob_course=Case(
                    When(
                        _ob_verified=True,
                        _ob_confirmed=True,
                        then=pg_writes.member_course_context(campaign, users.db),
                    ),
                ),
            )
    return users


@lru_cache(maxsize=64)
def _action_post_annotations(campaign: str, newsletter_offer: bool) -> dict[str, Any]:
    """Reuse the correlated expressions, never a user, address or query result.

    Django resolves copies against each caller's queryset. The member and
    verification checks still run together on every request.
    """
    email = OuterRef("email")
    annotations = _member_annotations(
        email=email,
        email_norm=Lower(email),
        course_campaign=campaign,
        newsletter_history_needed=newsletter_offer,
    )
    annotations["_ob_normalized_email"] = Lower("email")
    return annotations


def remember_action_post_member(user: Any, *, campaign: str, newsletter_offer: bool) -> None:
    from core.mail_preflight import remember_preflight

    remember_preflight(user, VERIFY_PURPOSE)
    if campaign:
        from course_management.observability.events import remember_event_schema

        from .handlers.course import remember_member_offer

        remember_member_offer(user, campaign)
        remember_event_schema(user)
        packed = getattr(user, "_ob_course", None)
        if hasattr(user, "_ob_course"):
            del user._ob_course
        if packed is not None:
            from core.request_cache import current_memo

            memo = current_memo()
            if memo is not None:
                _seed_course_context(memo, *pg_writes.unpack_course_context(packed, user._state.db))
    email = user.email or ""
    if not email or not email.isascii() or normalized(email) != user._ob_normalized_email:
        # The regular lookup uses Python's exact address normalization.
        return
    from courses.models.learner_profile import learner_profile_for

    state = _member_state_from_row(
        user,
        learner_profile_for(user),
        slack_join=None,
        course_campaign=campaign,
        newsletter_offer=newsletter_offer,
        newsletter_history_needed=newsletter_offer and _needs_newsletter_history(user),
    )
    setattr(user, _MEMBER_STATE_ATTR, state)


def member_state(
    user: Any,
    *,
    slack_join: Literal["panel", "submit"] | None = None,
    newsletter_offer: bool = False,
    course_campaign: str = "",
) -> MemberState:
    """The member's profile, verified account address and confirmed address.

    One read for the questionnaire's ``member_can_reuse`` and
    ``member_email_verified`` and the first-touch ``is_confirmed`` (they were
    four round trips on every submit, intake 3ce11420), plus whether a
    provider account is linked (the registration POST's newsletter
    ``already_confirmed`` read, intake 28d500c6), whether any enrollment exists
    (skips leaderboard profile invalidation when none), and whether a Slack
    request already exists.  Kept on the user object (along with the hydrated
    ``learner_profile`` relation) for the rest of the request;
    ``_save_profile_step`` drops it.
    """

    if user is None or not getattr(user, "pk", None):
        return _NO_MEMBER
    email = (user.email or "").strip()
    if not email and not slack_join and not newsletter_offer:
        return _NO_MEMBER
    cached = getattr(user, _MEMBER_STATE_ATTR, None)
    if (
        isinstance(cached, MemberState)
        and (not slack_join or cached.in_slack is not None)
        and (not newsletter_offer or cached.asks_newsletter is not None)
        and (not course_campaign or cached.course_campaign == course_campaign)
    ):
        return cached
    from django.contrib.auth import get_user_model

    from courses.models.learner_profile import LearnerProfile, learner_profile_for

    newsletter_history_needed = bool(
        (slack_join or newsletter_offer) and _needs_newsletter_history(user)
    )
    users = get_user_model().objects.filter(pk=user.pk)
    profile_cached = LearnerProfile.user.field.remote_field.is_cached(user)
    if not profile_cached:
        users = users.select_related("learner_profile")
    selected = ("pk", "is_active") if profile_cached else ("pk", "is_active", "learner_profile")
    users = users.only(*selected)
    row = users.annotate(
        **_member_annotations(
            email=email,
            email_norm=normalized(email),
            slack_join=slack_join,
            course_campaign=course_campaign,
            newsletter_history_needed=newsletter_history_needed,
        )
    ).first()
    if row is None:
        return _NO_MEMBER
    profile = learner_profile_for(user if profile_cached else row)
    if not profile_cached:
        if profile is not None:
            profile.user = user
        LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
    state = _member_state_from_row(
        row,
        profile,
        slack_join=slack_join,
        course_campaign=course_campaign,
        newsletter_offer=newsletter_offer,
        newsletter_history_needed=newsletter_history_needed,
    )
    if slack_join != "panel":
        setattr(user, _MEMBER_STATE_ATTR, state)
    return state


def _needs_newsletter_history(user: Any) -> bool:
    return (
        newsletter_consent.newsletter_state(user) == newsletter_consent.STATE_OFF
        and user.newsletter_preference_changed_at is None
    )


def _member_annotations(
    *,
    email: str | OuterRef,
    email_norm: str | OuterRef | Lower,
    course_campaign: str,
    newsletter_history_needed: bool,
    slack_join: Literal["panel", "submit"] | None = None,
) -> dict[str, Any]:
    from allauth.socialaccount.models import SocialAccount

    from courses.models.cohort import CourseRegistration, Enrollment
    from courses.models.email_verification import EmailVerification
    from slack_access.models import Application

    completion_fields: dict[str, Any] = {}
    if slack_join != "panel":
        completion_fields = {
            "_ob_confirmed": Exists(
                EmailVerification.objects.filter(
                    email_normalized=email_norm, confirmed_at__isnull=False
                )
            ),
            "_ob_social": Exists(SocialAccount.objects.filter(user_id=OuterRef("pk"))),
            "_ob_enrolled": Exists(Enrollment.objects.filter(student_id=OuterRef("pk"))),
            "_ob_user_reg": Exists(CourseRegistration.objects.filter(user_id=OuterRef("pk"))),
            "_ob_email_reg": Exists(CourseRegistration.objects.filter(email_normalized=email_norm)),
        }
    if course_campaign:
        completion_fields["_ob_campaign_reg"] = Exists(
            CourseRegistration.objects.filter(
                Q(user_id=OuterRef("pk")) | Q(email_normalized=email_norm),
                campaign__slug=course_campaign,
            )
        )
    applications = Application.objects.filter(user_id=OuterRef("pk"))
    slack_fields: dict[str, Any] = {"_ob_slack_app": Exists(applications)}
    if newsletter_history_needed:
        from community_base.events.models import EventRegistration

        completion_fields["_ob_newsletter_history"] = Exists(
            CourseRegistration.objects.filter(
                Q(user_id=OuterRef("pk")) | (Q(email_normalized=email_norm) if email_norm else Q()),
                accepted_newsletter=True,
            )
        ) | Exists(
            EventRegistration.objects.filter(
                Q(user_id=OuterRef("pk")) | (Q(normalized_email=email_norm) if email_norm else Q()),
                newsletter_consent=True,
            )
        )
    if slack_join:
        from accounts.identity_resolution import IDENTITY_ELIGIBLE_STATES
        from accounts_ext.models import IdentityState
        from slack_access.existing_member import trusted_memberships

        slack_fields = {
            "_ob_slack_state": Subquery(applications.values("state")[:1]),
            "_ob_slack_roster": Exists(trusted_memberships(OuterRef("pk"))),
            "_ob_bad_identity": Exists(
                IdentityState.objects.filter(user_id=OuterRef("pk")).exclude(
                    identity_state__in=IDENTITY_ELIGIBLE_STATES
                )
            ),
        }
    addresses = EmailAddress.objects.filter(user_id=OuterRef("pk"), verified=True)
    if isinstance(email, OuterRef):
        # SQLite's iexact uses LIKE and cannot escape wildcards in a column RHS.
        addresses = addresses.filter(Exact(Upper("email"), Upper(email)))
    else:
        addresses = addresses.filter(email__iexact=email)
    return {
        "_ob_verified": Exists(addresses) if email else Value(False),
        "_ob_slack_pi": Exists(
            PendingIntent.objects.filter(
                user_id=OuterRef("pk"), action="slack", completed_at__isnull=False
            )
        ),
        **completion_fields,
        **slack_fields,
    }


def _member_state_from_row(
    row: Any,
    profile: LearnerProfile | None,
    *,
    slack_join: Literal["panel", "submit"] | None,
    course_campaign: str,
    newsletter_offer: bool,
    newsletter_history_needed: bool,
) -> MemberState:
    asks_newsletter = newsletter_history_needed and not row._ob_newsletter_history
    return MemberState(
        email_verified=bool(row._ob_verified),
        address_confirmed=bool(getattr(row, "_ob_confirmed", False)),
        profile=profile,
        has_social=bool(getattr(row, "_ob_social", False)),
        has_enrollments=bool(getattr(row, "_ob_enrolled", True)),
        has_public_enrollments=bool(getattr(row, "_ob_enrolled", True)),
        has_user_registrations=bool(getattr(row, "_ob_user_reg", True)),
        has_email_registrations=bool(getattr(row, "_ob_email_reg", True)),
        has_slack_application=(
            row._ob_slack_state is not None if slack_join else bool(row._ob_slack_app)
        ),
        has_completed_slack_intent=bool(row._ob_slack_pi),
        slack_application_state=row._ob_slack_state if slack_join else None,
        in_slack=(
            bool(
                row.is_active
                and row._ob_verified
                and not row._ob_bad_identity
                and row._ob_slack_roster
            )
            if slack_join
            else None
        ),
        asks_slack_newsletter=bool(slack_join and asks_newsletter),
        asks_newsletter=asks_newsletter if slack_join or newsletter_offer else None,
        course_campaign=course_campaign,
        has_campaign_registration=bool(getattr(row, "_ob_campaign_reg", True)),
    )


def forget_member_state(user: Any) -> None:
    if user is not None and hasattr(user, _MEMBER_STATE_ATTR):
        delattr(user, _MEMBER_STATE_ATTR)


def _seed_new_user_member_state(user: Any, *, profile: Any = None) -> None:
    """Seed ``MemberState`` on a newly created account so handlers skip extra reads."""

    if user is None:
        return
    setattr(
        user,
        _MEMBER_STATE_ATTR,
        MemberState(
            email_verified=True,
            address_confirmed=True,
            profile=profile,
            has_social=False,
            has_enrollments=False,
            has_public_enrollments=False,
            has_user_registrations=False,
            has_email_registrations=False,
            has_slack_application=False,
            has_completed_slack_intent=False,
            has_campaign_registration=False,
        ),
    )


#: Process-local cache for active course campaign preparation (the campaign,
#: its hosting family, and whether its cohort links signup events).  Cleared
#: automatically on any write to those models via ``core.ttl_cache``.
_COURSE_PREP_CACHE: MonotonicTTLCache[str, tuple[Any, Any, bool]] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset(
        {
            "courses.course",
            "courses.cohort",
            "courses.registrationcampaign",
            "event_registrants.cohortsignupevents",
        }
    ),
)


def _warm_course_context(context: Mapping[str, Any] | None) -> None:
    """Seed request-memo entries for ``course`` campaign reads from ``_COURSE_PREP_CACHE``."""

    slug = (context or {}).get("campaign")
    if not isinstance(slug, str) or not slug:
        return
    try:
        from core.request_cache import current_memo
    except Exception:
        return
    memo = current_memo()
    if memo is None:
        return
    campaign_key = ("onboarding.course.campaign", slug)
    if campaign_key in memo and memo[campaign_key] is not None:
        cached_campaign = memo[campaign_key]
        if f"courses.hosting_family:{cached_campaign.pk}" in memo:
            return

    try:
        campaign, family, has_events = _COURSE_PREP_CACHE.get_or_compute(
            slug, lambda: _load_course_context(slug)
        )
    except ValidationError:
        memo[campaign_key] = None
        return
    _seed_course_context(memo, campaign, family, has_events)


def _seed_course_context(
    memo: dict[Any, Any], campaign: Any, family: Any, has_events: bool
) -> None:
    memo[("onboarding.course.campaign", campaign.slug)] = campaign
    memo[f"courses.hosting_family:{campaign.pk}"] = family
    if campaign.current_course_id is not None:
        memo[("event_registrants.cohort_has_signup_events", campaign.current_course_id)] = (
            has_events
        )


def _load_course_context(slug: str) -> tuple[Any, Any, bool]:
    from courses.models.cohort import RegistrationCampaign
    from courses.services.registration_campaigns import hosting_family
    from event_registrants.models import CohortSignupEvents

    using = router.db_for_read(RegistrationCampaign)
    if pg_writes.is_postgres(using):
        pg_ctx = pg_writes.pg_load_course_context(slug, using=using)
        if pg_ctx is None:
            raise ValidationError("Registration for this course is closed.")
        return pg_ctx

    # A family offers the campaign promoting its newest visible edition, with
    # campaign id breaking a tie on the same edition. Resolve that common case
    # with the campaign and signup-event flag in one read.
    competitors = RegistrationCampaign.objects.filter(
        is_active=True,
        current_course__visible=True,
        current_course__course_id=OuterRef("current_course__course_id"),
    ).filter(
        Q(current_course__year__gt=OuterRef("current_course__year"))
        | Q(
            current_course__year=OuterRef("current_course__year"),
            current_course_id__gt=OuterRef("current_course_id"),
        )
        | Q(current_course_id=OuterRef("current_course_id"), pk__lt=OuterRef("pk"))
    )
    campaign: Any = (
        RegistrationCampaign.objects.select_related("current_course__course")
        .filter(slug=slug, is_active=True)
        .annotate(
            _ob_competing_offer=Exists(competitors),
            _ob_has_events=Exists(
                CohortSignupEvents.objects.filter(cohort_id=OuterRef("current_course_id"))
            ),
        )
        .first()
    )
    if campaign is None:
        raise ValidationError("Registration for this course is closed.")
    cohort = campaign.current_course
    if not getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True):
        family = None
    elif (
        cohort
        and cohort.visible
        and cohort.course
        and cohort.course.visible
        and not campaign._ob_competing_offer
    ):
        family = cohort.course
    else:
        family = hosting_family(campaign)
    return campaign, family, bool(campaign._ob_has_events)


#: Per-request deferred cache invalidation for the confirm hot path.
#: ``forget_member_home`` and ``bump_learner_state`` fire once per written row
#: (up to 10 Redis round trips on a member confirm).  Collecting them during
#: the completion transaction avoids Redis I/O while holding PostgreSQL locks,
#: and flushing once right after ``COMMIT`` sends at most 2 Redis calls (one
#: ``delete_many`` + one ``set_many``).  A brand-new account skips everything
#: (0 Redis calls: no cached entry can exist for it yet).
_CACHE_BATCH_KEY = ("onboarding.cache_batch",)
_CACHE_SKIP_KEY = ("onboarding.cache_skip_new_user",)
_suppress_all_cache: ContextVar[bool] = ContextVar("onboarding.suppress_all_cache", default=False)
_local_cache_batch: ContextVar[dict[str, Any] | None] = ContextVar(
    "onboarding.local_cache_batch", default=None
)
_cache_wrappers_installed = False
_orig_forget_member_home: Any = None
_orig_bump_learner_state: Any = None
_orig_bump_version: Any = None
_orig_shared_ttl_clear: Any = None
_orig_invalidate_event_records_on_commit: Any = None
_orig_mark_public_counts_changed: Any = None
_wrapped_mark_counts_fn: Any = None


def _ensure_cache_wrappers() -> None:
    """Patch per-row and per-model invalidators to batch (or skip) within a completion."""

    global _cache_wrappers_installed, _orig_forget_member_home, _orig_bump_learner_state
    global _orig_bump_version, _orig_shared_ttl_clear
    global _orig_invalidate_event_records_on_commit, _orig_mark_public_counts_changed
    global _wrapped_mark_counts_fn
    if _cache_wrappers_installed:
        return
    from core import page_cache as _page_cache
    from core.ttl_cache import SharedTTLCache
    from courses.services import learner_state as _learner_state
    from courses.services import member_home_cache as _member_home_cache
    from courses.views import course_leaderboard_breakdown as _breakdown
    from events import queries as _event_queries

    _orig_forget_member_home = _member_home_cache.forget_member_home
    _orig_bump_learner_state = _learner_state.bump_learner_state
    _orig_bump_version = _breakdown._bump_version
    _orig_shared_ttl_clear = SharedTTLCache.clear
    _orig_invalidate_event_records_on_commit = (
        _event_queries.invalidate_event_record_caches_on_commit
    )
    _orig_mark_public_counts_changed = _page_cache.mark_public_counts_changed

    def _batch_state() -> dict[str, Any] | None:
        try:
            from core.request_cache import current_memo
        except Exception:
            return _local_cache_batch.get()
        memo = current_memo()
        if memo is None:
            return _local_cache_batch.get()
        return memo.get(_CACHE_BATCH_KEY)  # type: ignore[no-any-return]

    def _skip_ids() -> frozenset[Any]:
        try:
            from core.request_cache import current_memo
        except Exception:
            return frozenset()
        memo = current_memo()
        if memo is None:
            return frozenset()
        return frozenset(memo.get(_CACHE_SKIP_KEY, ()))

    def _wrapped_forget(user_id: Any) -> None:
        if _suppress_all_cache.get() or user_id is None:
            return
        skipped = _skip_ids()
        if skipped and user_id in skipped:
            return
        state = _batch_state()
        if state is None or not state.get("active"):
            fn = _member_home_cache.forget_member_home
            (_orig_forget_member_home if fn is _wrapped_forget else fn)(user_id)
            return
        state["member_ids"].add(user_id)

    def _wrapped_bump(*, user_ids: Any = (), emails: Any = ()) -> None:
        if _suppress_all_cache.get():
            return
        ids = {int(item) for item in user_ids or () if item is not None}
        mails = {str(item).strip().lower() for item in emails or () if str(item).strip()}
        if not ids and not mails:
            return
        skipped = _skip_ids()
        if skipped and ids:
            ids = {uid for uid in ids if uid not in skipped}
            if not ids:
                return
        state = _batch_state()
        if state is None or not state.get("active"):
            fn = _learner_state.bump_learner_state
            (_orig_bump_learner_state if fn is _wrapped_bump else fn)(
                user_ids=list(ids), emails=list(mails)
            )
            return
        state["learner_ids"].update(ids)
        state["learner_emails"].update(mails)

    def _wrapped_bump_version(key: str) -> None:
        if _suppress_all_cache.get() or not key:
            return
        if key.startswith("leaderboard_profile_version:"):
            raw_uid = key.removeprefix("leaderboard_profile_version:")
            if raw_uid.isdigit() and int(raw_uid) in _skip_ids():
                return
        state = _batch_state()
        if state is None or not state.get("active"):
            fn = _breakdown._bump_version
            (_orig_bump_version if fn is _wrapped_bump_version else fn)(key)
            return
        state["version_keys"].add(key)

    def _wrapped_shared_clear(self: Any) -> None:
        if _suppress_all_cache.get():
            return
        state = _batch_state()
        if state is None or not state.get("active"):
            _orig_shared_ttl_clear(self)
            return
        state["shared_gen_keys"].add(self._generation_key())

    def _wrapped_invalidate_event_records_on_commit() -> None:
        if _suppress_all_cache.get():
            return
        state = _batch_state()
        if state is None or not state.get("active"):
            fn = _event_queries.invalidate_event_record_caches_on_commit
            (
                _orig_invalidate_event_records_on_commit
                if fn is _wrapped_invalidate_event_records_on_commit
                else fn
            )()
            return
        with _event_queries._short_cache_lock:
            _event_queries._by_path_cache.clear()
        _event_queries._PUBLISHED_RECORDS_STAMP_CACHE.clear()
        _event_queries._UPCOMING_RECORDS_CACHE.clear()
        state["shared_gen_keys"].add(
            _event_queries._PUBLISHED_RECORDS_STAMP_CACHE._shared._generation_key()
        )
        state["shared_gen_keys"].add(
            _event_queries._UPCOMING_RECORDS_CACHE._shared._generation_key()
        )

    def _wrapped_mark_counts() -> None:
        if _suppress_all_cache.get():
            return
        state = _batch_state()
        if state is None or not state.get("active"):
            fn = _page_cache.mark_public_counts_changed
            (_orig_mark_public_counts_changed if fn is _wrapped_mark_counts else fn)()
            return
        state["mark_public_counts"] = True

    _wrapped_mark_counts_fn = _wrapped_mark_counts
    _member_home_cache.forget_member_home = _wrapped_forget  # type: ignore[method-assign]
    _learner_state.bump_learner_state = _wrapped_bump  # type: ignore[method-assign]
    _breakdown._bump_version = _wrapped_bump_version  # type: ignore[method-assign]
    SharedTTLCache.clear = _wrapped_shared_clear  # type: ignore[method-assign]
    _event_queries.invalidate_event_record_caches_on_commit = (  # type: ignore[method-assign]
        _wrapped_invalidate_event_records_on_commit
    )
    _page_cache.mark_public_counts_changed = _wrapped_mark_counts  # type: ignore[method-assign]
    _cache_wrappers_installed = True


def _begin_cache_batch() -> dict[str, Any]:
    from core.request_cache import current_memo

    _ensure_cache_wrappers()
    memo = current_memo()
    if memo is not None:
        existing = memo.get(_CACHE_BATCH_KEY)
        if isinstance(existing, dict) and existing.get("active"):
            return existing
    else:
        local_existing = _local_cache_batch.get()
        if isinstance(local_existing, dict) and local_existing.get("active"):
            return local_existing
    state: dict[str, Any] = {
        "active": True,
        "member_ids": set(),
        "learner_ids": set(),
        "learner_emails": set(),
        "version_keys": set(),
        "shared_gen_keys": set(),
        "mark_public_counts": False,
    }
    if memo is not None:
        memo[_CACHE_BATCH_KEY] = state
    else:
        _local_cache_batch.set(state)
    return state


def _discard_cache_batch() -> None:
    _local_cache_batch.set(None)
    try:
        from core.request_cache import current_memo
    except Exception:
        return
    memo = current_memo()
    if memo is not None:
        memo.pop(_CACHE_BATCH_KEY, None)


def _mark_new_user_skip(user_id: Any) -> None:
    try:
        from core.request_cache import current_memo
    except Exception:
        return
    memo = current_memo()
    if memo is not None and user_id is not None:
        memo.setdefault(_CACHE_SKIP_KEY, set()).add(user_id)


# As with relay submission, bound the backlog per process. Only disposable
# cache invalidations go here. Jobs are durable in the confirmation transaction.
_cache_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="confirm-cache")
_cache_slots = BoundedSemaphore(32)


def _submit_cache_flush(flush: Callable[[], None]) -> None:
    if _cache_slots.acquire(blocking=False):
        try:
            future = _cache_pool.submit(flush)
        except RuntimeError:
            _cache_slots.release()
        else:
            future.add_done_callback(lambda _: _cache_slots.release())
            return
    # Preserve invalidation on shutdown or overload.
    flush()


def _flush_cache_batch(*, confirmed_user_id: int | None = None) -> None:
    """Flush all collected invalidations in one post-commit Redis call (Lua EVAL on prod)."""

    import pickle
    import uuid

    try:
        from core.request_cache import current_memo
    except Exception:
        _discard_cache_batch()
        return
    memo = current_memo()
    state = memo.get(_CACHE_BATCH_KEY) if memo is not None else _local_cache_batch.get()
    _discard_cache_batch()
    if not state:
        return

    member_ids = sorted(state.get("member_ids") or ())
    learner_ids = sorted(state.get("learner_ids") or ())
    learner_emails = sorted(state.get("learner_emails") or ())
    version_keys = sorted(state.get("version_keys") or ())
    shared_gen_keys = sorted(state.get("shared_gen_keys") or ())
    mark_counts = bool(state.get("mark_public_counts"))

    in_atomic = False
    try:
        in_atomic = transaction.get_connection().in_atomic_block
    except Exception:
        in_atomic = False

    from django.core.cache import caches

    from core.cache_backends import FailOpenRedisCache
    from core.home_auth_cache import batch_profile_generation

    background = (
        confirmed_user_id is not None
        and not in_atomic
        and isinstance(caches["default"], FailOpenRedisCache)
    )
    generation = (
        batch_profile_generation(confirmed_user_id)
        if background and confirmed_user_id is not None
        else None
    )
    if member_ids or learner_ids or learner_emails or version_keys or shared_gen_keys or generation:
        from core.ttl_cache import _SHARED_GENERATION_TIMEOUT
        from courses.services.learner_state import (
            _LEARNER_STAMP_TIMEOUT,
            _email_stamp_key,
            _user_stamp_key,
        )
        from courses.services.member_home_cache import member_home_key

        member_keys = [member_home_key(uid) for uid in member_ids]
        stamp_timeout = int(_LEARNER_STAMP_TIMEOUT)
        gen_timeout = int(_SHARED_GENERATION_TIMEOUT)

        def _flush_default() -> None:
            try:
                from django.core.cache import caches

                backend = caches["default"]
                write_pickled = getattr(backend, "set_many_pickled", None)
                if callable(write_pickled):
                    none_blob = pickle.dumps(None, pickle.HIGHEST_PROTOCOL)
                    items: dict[str, tuple[bytes, int]] = {
                        key: (none_blob, 1) for key in member_keys
                    }
                    for uid in learner_ids:
                        items[_user_stamp_key(uid)] = (
                            pickle.dumps(uuid.uuid4().hex, pickle.HIGHEST_PROTOCOL),
                            stamp_timeout,
                        )
                    for mail in learner_emails:
                        items[_email_stamp_key(mail)] = (
                            pickle.dumps(uuid.uuid4().hex, pickle.HIGHEST_PROTOCOL),
                            stamp_timeout,
                        )
                    for vkey in version_keys:
                        items[vkey] = (
                            pickle.dumps(uuid.uuid4().hex, pickle.HIGHEST_PROTOCOL),
                            gen_timeout,
                        )
                    for gkey in shared_gen_keys:
                        items[gkey] = (
                            pickle.dumps(uuid.uuid4().hex, pickle.HIGHEST_PROTOCOL),
                            gen_timeout,
                        )
                    if generation:
                        key, ttl = generation
                        items[key] = (pickle.dumps(uuid.uuid4().hex, pickle.HIGHEST_PROTOCOL), ttl)
                    write_pickled(items)
                    return

                if member_keys:
                    backend.delete_many(member_keys)

                mapping: dict[str, str] = {
                    **{_user_stamp_key(uid): uuid.uuid4().hex for uid in learner_ids},
                    **{_email_stamp_key(mail): uuid.uuid4().hex for mail in learner_emails},
                    **{vkey: uuid.uuid4().hex for vkey in version_keys},
                    **{gkey: uuid.uuid4().hex for gkey in shared_gen_keys},
                }
                if mapping:
                    backend.set_many(mapping, stamp_timeout)
            except Exception:
                logger.warning("onboarding batched cache flush failed", exc_info=True)

        if background:
            _submit_cache_flush(_flush_default)
        else:
            _flush_default()
        if in_atomic:
            try:
                transaction.on_commit(_flush_default)
            except Exception:
                logger.warning("onboarding batched cache on-commit failed", exc_info=True)

    if mark_counts:
        from core import page_cache as _page_cache

        def _flush_counts() -> None:
            fn = _page_cache.mark_public_counts_changed
            (_orig_mark_public_counts_changed if fn is _wrapped_mark_counts_fn else fn)()

        if in_atomic:
            try:
                transaction.on_commit(_flush_counts)
            except Exception:
                logger.warning("onboarding batched public-counts on-commit failed", exc_info=True)
        elif background:
            _submit_cache_flush(_flush_counts)
        else:
            _flush_counts()


def _warm_confirm_reads(intent: PendingIntent) -> None:
    """Prime per-process caches the completion needs, before the first write."""

    if intent.action == "course":
        _warm_course_context(intent.context)
    try:
        from course_management.observability.events import event_schema_version

        event_schema_version()
    except Exception:
        pass


def member_email_verified(user: Any) -> bool:
    if user is None or not user.email:
        return False
    if isinstance(getattr(user, _MEMBER_STATE_ATTR, None), MemberState):
        return member_state(user).email_verified
    return is_account_email_verified(user, user.email)


def member_can_reuse(user: Any) -> bool:
    """A signed-in member whose profile step is done and whose address is verified skips it.

    One read (``member_state``): every event, course, worksheet and newsletter
    POST asks it, so it stays a single indexed lookup on the hot path.
    """

    return member_state(user).can_reuse


def member_questionnaire_initial(
    user: Any, *, course_campaign: str = ""
) -> tuple[dict[str, str], bool]:
    """The questionnaire's prefills and verification flag in the one member read.

    The start view rendered both from separate round trips: the profile row
    for the bio/links prefills (``slack_access.request_details.profile_initial``)
    and the verified-address row for the "we'll send a link" note
    (``is_account_email_verified``).  Both ride ``member_state``'s single
    SELECT already, so a signed-in GET costs one standby read instead of two.
    Returns ``(initial, needs_verification)``; anonymous callers get ``({}, False)``.
    """

    if user is None or not getattr(user, "is_authenticated", False):
        return {}, False
    state = member_state(user, course_campaign=course_campaign)
    profile = state.profile
    if profile is None:
        return {}, not state.email_verified
    from slack_access.request_details import PROFILE_FIELDS

    initial = {name: str(getattr(profile, name, "") or "") for name in PROFILE_FIELDS}
    return initial, not state.email_verified


def action_title(intent: PendingIntent) -> str:
    """What the visitor asked for, for this intent ("register for <event>")."""

    handler = get_handler(intent.action)
    if handler is None:
        return ""
    if intent.action == "course":
        from .handlers.course import verification_offer

        if verification_offer(intent.context or {}) is None:
            _warm_course_context(intent.context)
    try:
        return handler.describe(intent.context or {})
    except (LookupError, ValueError, TypeError, ValidationError):
        return handler.title


def address_has_account(intent: PendingIntent) -> bool:
    """Whether the intent's address already belongs to an account.

    One indexed UNION probe instead of two separate ``EXISTS`` round trips:
    the address row's ``UPPER(email)`` index and the account row's
    ``UPPER(email)`` index answer together.
    """

    from django.contrib.auth import get_user_model
    from django.db.models.expressions import RawSQL

    if intent.user_id is not None:
        return True
    email = intent.email_normalized
    User = get_user_model()
    user_table = User._meta.db_table
    user_pk = User._meta.pk.column
    user_email = User._meta.get_field("email").column
    address_table = EmailAddress._meta.db_table
    address_user = EmailAddress._meta.get_field("user").column
    address_email = EmailAddress._meta.get_field("email").column
    union = (
        f"SELECT {address_user} FROM {address_table}"
        f" WHERE UPPER({address_email}) = UPPER(%s)"
        f" UNION SELECT {user_pk} FROM {user_table}"
        f" WHERE UPPER({user_email}) = UPPER(%s)"
    )
    return User.objects.filter(pk__in=RawSQL(union, (email, email))).exists()


def _completes_at_once(handler: ActionHandler, user: Any, *, course_campaign: str = "") -> bool:
    """A signed-in member skips the emailed link when the address is already proven.

    Every action needs the account address verified; an event, course or
    worksheet also needs the address itself confirmed by one of our links
    (the first-touch rule, ``courses.services.email_verification``).
    """

    if user is None:
        return False
    state = member_state(user, course_campaign=course_campaign)
    if not state.email_verified:
        return False
    return state.address_confirmed or not handler.requires_confirmed_address


def profile_payload(cleaned_data: dict[str, Any]) -> dict[str, Any]:
    """The questionnaire's profile details, as the intent keeps them until the click.

    The same fields as the Slack request (``request_details.PROFILE_FIELDS``),
    validated by ``SlackProfileForm``: a short bio and optional links.
    """

    from slack_access.request_details import PROFILE_FIELDS

    return {name: str(cleaned_data.get(name) or "").strip() for name in PROFILE_FIELDS}


def profile_step_values(intent: PendingIntent) -> dict[str, str]:
    """The intent's questionnaire profile step, as a profile write would store it.

    Empty when the bio is blank: the profile step only ever writes alongside a
    bio, so the course and download handlers carry exactly this and the
    engine's follow-up write usually finds nothing left to change.
    """

    from slack_access.request_details import PROFILE_FIELDS

    entrance = intent.entrance or {}
    if not str(entrance.get("about_me") or "").strip():
        return {}
    return {
        name: str(entrance.get(name) or "").strip()
        for name in PROFILE_FIELDS
        if str(entrance.get(name) or "").strip()
    }


# ---- starting an intent ---------------------------------------------------


def _handler(action: str) -> ActionHandler:
    handler = get_handler(action)
    if handler is None:
        raise LookupError(f"no onboarding handler for {action!r}")
    return handler


def clean_context(
    handler: ActionHandler, context: dict[str, Any] | None, email: str = ""
) -> dict[str, Any]:
    """The handler-validated context; a partner code only while it is usable.

    An unknown, expired, disabled or exhausted code, or one whose company
    domain rule ``email`` fails, is dropped silently (attribution only).
    """

    from .partner_codes import usable_code

    raw = dict(context or {})
    code = usable_code(raw.pop(PARTNER_CODE_KEY, ""), email)
    if handler.kind == "course":
        from .handlers.course import verification_offer

        if verification_offer(raw) is None:
            _warm_course_context(raw)
    cleaned = handler.validate(raw)
    if code is not None:
        cleaned[PARTNER_CODE_KEY] = code.code
    return cleaned


def _confirm_url(token: str) -> str:
    return f"{site_url()}{reverse('onboarding:confirm', args=[token])}"


def _issue_token(intent: PendingIntent, now: datetime) -> str:
    token = secrets.token_urlsafe(32)
    intent.token_hash = _token_hash(token)
    intent.expires_at = now + INTENT_TTL
    intent.send_count = (intent.send_count or 0) + 1
    intent.last_sent_at = now
    return token


def _send_verify_mail(
    intent: PendingIntent, token: str, *, policy: MailPolicy | None = None
) -> bool:
    from community_base.mail.models import EmailDelivery

    delivery = queue_mail(
        purpose=VERIFY_PURPOSE,
        to=intent.email_normalized,
        context={"action_title": action_title(intent), "confirm_url": _confirm_url(token)},
        idempotency_key=mail_idempotency_key(
            VERIFY_PURPOSE, str(intent.pk), _token_hash(token)[:24]
        ),
        category="account",
        user=intent.user,
        extra=({"reply_to": settings.SITE_CONTACT_EMAIL} if settings.SITE_CONTACT_EMAIL else None),
        policy=policy,
    )
    return delivery.state == EmailDelivery.State.PENDING


def start_intent(
    *,
    action: str,
    email: str,
    user: Any = None,
    entrance: dict[str, Any] | None = None,
    answers: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    newsletter: bool = False,
    now: datetime | None = None,
    session_fold: pg_writes.PgSessionFold | None = None,
) -> StartResult:
    """Store a requested action; complete it now or email the confirm link.

    ``user`` is the signed-in starter (``None`` for a visitor).  A member whose
    account address is verified completes at once with no email to confirm.
    Anyone else gets one verification email.  A second submit for the same
    action, address and context replaces the answers and sends a fresh link
    (the old one stops working), up to ``MAX_SENDS``.
    """

    import uuid

    now = now or timezone.now()
    handler = _handler(action)
    if handler.newsletter_is_action and not newsletter:
        raise ValidationError("The newsletter needs its explicit consent box.")
    if user is not None and not getattr(user, "is_authenticated", False):
        user = None
    email_normalized = normalized(user.email if user is not None else email)
    if not email_normalized:
        raise ValidationError("An email address is required.")
    campaign = (context or {}).get("campaign") if action == "course" else None
    at_once = _completes_at_once(
        handler, user, course_campaign=campaign if isinstance(campaign, str) else ""
    )
    if not at_once and isinstance(campaign, str) and campaign and pg_writes.is_postgres():
        from .handlers.course import prepare_verification_offer

        prepare_verification_offer(campaign, user, VERIFY_PURPOSE)
    cleaned_context = clean_context(handler, context, email_normalized)
    fields: dict[str, Any] = {
        "entrance": dict(entrance or {}),
        "answers": dict(answers or {}),
        "newsletter_consent": newsletter is True,
        "consented_at": now if newsletter is True else None,
    }
    new_pub_id = (
        session_fold.expected_public_id
        if (session_fold is not None and session_fold.expected_public_id is not None)
        else uuid.uuid4()
    )
    # Read before the transaction (the standby until the first write): the
    # member state is one read, and expired intents are purged by the
    # worker's daily schedule, not here (intake 3ce11420).
    if at_once:
        intent = PendingIntent(
            public_id=new_pub_id,
            action=action,
            context=cleaned_context,
            email=user.email,
            email_normalized=email_normalized,
            user=user,
            token_hash=_token_hash(secrets.token_urlsafe(32)),
            expires_at=now + INTENT_TTL,
            **fields,
        )
        _warm_confirm_reads(intent)
        handler.prepare(intent)
        at_once_fold = session_fold if action != "course" else None
        _begin_cache_batch()
        try:
            with transaction.atomic():
                # Saved once as a completed row at the end of ``_complete``
                # instead of an ``INSERT`` followed by an ``UPDATE``.
                completion = _complete(
                    intent,
                    handler,
                    proven=False,
                    now=now,
                    session_fold=at_once_fold,
                )
        except Exception:
            _discard_cache_batch()
            raise
        _flush_cache_batch()
        return StartResult(completion.intent, session_folded=completion.session_folded)
    # Resolve once before the write transaction, while policy reads can use the standby.
    from core.mail_preflight import use_preflight

    with use_preflight(user, VERIFY_PURPOSE):
        policy = mail_policy(VERIFY_PURPOSE, category="account", to=email_normalized, user=user)
    preview_intent = PendingIntent(action=action, context=cleaned_context)
    verify_title = action_title(preview_intent)
    if pg_writes.is_postgres():
        token = secrets.token_urlsafe(32)
        token_hash = _token_hash(token)
        with transaction.atomic():
            pg_started = pg_writes.pg_start_intent_and_mail_cte(
                action=action,
                raw_email=email,
                email_normalized=email_normalized,
                user=user,
                cleaned_context=cleaned_context,
                fields=fields,
                now=now,
                new_public_id=new_pub_id,
                token_hash=token_hash,
                action_title=verify_title,
                confirm_url=_confirm_url(token),
                purpose=VERIFY_PURPOSE,
                policy=policy,
                max_sends=MAX_SENDS,
                daily_limit=DAILY_ADDRESS_INTENTS,
                intent_ttl=INTENT_TTL,
                session_fold=session_fold,
            )
            if pg_started is not None:
                started_intent, queued, folded = pg_started
                return StartResult(
                    started_intent, confirmation_queued=queued, session_folded=folded
                )
    with transaction.atomic():
        existing, recent = _existing_and_recent(
            action, email_normalized, user, cleaned_context, now
        )
        if existing is not None:
            intent = existing
            # The locked lookup matched this very starter by user_id.
            intent.user = user
        else:
            intent = PendingIntent(
                action=action,
                context=cleaned_context,
                email=(user.email if user is not None else email).strip(),
                email_normalized=email_normalized,
                user=user,
            )
        for name, value in fields.items():
            setattr(intent, name, value)
        if (
            intent.pk is not None and intent.send_count >= MAX_SENDS
        ) or recent >= DAILY_ADDRESS_INTENTS:
            if intent.pk is None:
                # Kept without mailing: an explicit resend can still send it.
                intent.token_hash = _token_hash(secrets.token_urlsafe(32))
                intent.expires_at = now + INTENT_TTL
            intent.save()
            return StartResult(intent)
        token = _issue_token(intent, now)
        pg_queued = pg_writes.pg_save_intent_and_queue_verify_mail(
            intent,
            token_hash_prefix=intent.token_hash[:24],
            action_title=verify_title,
            confirm_url=_confirm_url(token),
            purpose=VERIFY_PURPOSE,
            policy=policy,
        )
        if pg_queued is not None:
            confirmation_queued = pg_queued
        else:
            intent.save()
            confirmation_queued = _send_verify_mail(intent, token, policy=policy)
    return StartResult(intent, confirmation_queued=confirmation_queued)


def _existing_and_recent(
    action: str,
    email_normalized: str,
    user: Any,
    context: dict[str, Any],
    now: datetime,
) -> tuple[PendingIntent | None, int]:
    """The open intent this submit reuses, and the address's other sends today.

    One locked read for what were two statements (the reusable intent and the
    daily-budget count): every intent of the address that is either open or
    mailed in the last day.  The reusable one is the first open intent for
    the same action, starter and context; the budget counts the others mailed
    in the window, as ``_address_budget_left`` does.
    """

    user_id = user.pk if user is not None else None
    since = now - timedelta(days=1)
    rows = list(
        PendingIntent.objects.select_for_update()
        .filter(email_normalized=email_normalized)
        .filter(
            Q(last_sent_at__gte=since)
            | Q(action=action, user_id=user_id, completed_at__isnull=True, expires_at__gt=now)
        )
        .order_by("pk")
    )
    existing = next(
        (
            row
            for row in rows
            if row.action == action
            and row.user_id == user_id
            and row.completed_at is None
            and row.expires_at > now
            and row.context == context
        ),
        None,
    )
    recent = sum(
        1
        for row in rows
        if row.last_sent_at is not None
        and row.last_sent_at >= since
        and (existing is None or row.pk != existing.pk)
    )
    return existing, recent


def purge_expired(now: datetime | None = None) -> int:
    """Delete unconfirmed intents whose link expired ``PURGE_AFTER`` ago.

    Run by the worker's daily ``onboarding.purge-expired`` schedule; a submit
    no longer pays for it (intake 3ce11420).
    """

    now = now or timezone.now()
    with transaction.atomic():
        # A resend can extend the expiration while the worker is running.
        # Keep the rows locked from selection through Django's delete.
        stale = list(
            PendingIntent.objects.select_for_update()
            .filter(completed_at__isnull=True, expires_at__lt=now - PURGE_AFTER)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        deleted, _ = PendingIntent.objects.filter(pk__in=stale).delete()
    return deleted


def _address_budget_left(email_normalized: str, now: datetime, *, exclude_pk: int | None) -> bool:
    recent = PendingIntent.objects.filter(
        email_normalized=email_normalized, last_sent_at__gte=now - timedelta(days=1)
    )
    if exclude_pk is not None:
        recent = recent.exclude(pk=exclude_pk)
    return recent.count() < DAILY_ADDRESS_INTENTS


def resend(intent: PendingIntent, now: datetime | None = None, *, from_link: bool = False) -> str:
    """Send a fresh link; return ``sent``, ``cooldown``, ``limit`` or ``done``."""

    from core.mail_templates import published_version
    from core.runtime_config import get_bool_setting

    now = now or timezone.now()
    # Prime template version, dry-run flag, and handler description before the
    # transaction so these configuration/catalog reads can still use the standby.
    published_version(VERIFY_PURPOSE)
    get_bool_setting("relay.transactional_dry_run")
    verify_title = action_title(intent)
    since = now - timedelta(days=1)
    with transaction.atomic():
        target_filter = (
            Q(pk=intent.pk, token_hash=intent.token_hash) if from_link else Q(pk=intent.pk)
        )
        rows = list(
            PendingIntent.objects.select_for_update()
            .filter(email_normalized=intent.email_normalized)
            .filter(target_filter | Q(last_sent_at__gte=since))
            .order_by("pk")
        )
        current = next(
            (
                row
                for row in rows
                if row.pk == intent.pk and (not from_link or row.token_hash == intent.token_hash)
            ),
            None,
        )
        if current is None:
            raise IntentError("invalid")
        if current.completed_at is not None:
            intent.completed_at = current.completed_at
            return DONE
        if current.send_count >= MAX_SENDS:
            intent.send_count = current.send_count
            return LIMIT
        if current.last_sent_at and now - current.last_sent_at < RESEND_COOLDOWN:
            intent.last_sent_at = current.last_sent_at
            return COOLDOWN
        recent_other = sum(
            1
            for row in rows
            if row.pk != current.pk and row.last_sent_at is not None and row.last_sent_at >= since
        )
        if recent_other >= DAILY_ADDRESS_INTENTS:
            return LIMIT
        token = _issue_token(current, now)
        policy = mail_policy(
            VERIFY_PURPOSE, category="account", to=current.email_normalized, user=current.user
        )
        pg_queued = pg_writes.pg_save_intent_and_queue_verify_mail(
            current,
            token_hash_prefix=current.token_hash[:24],
            action_title=verify_title,
            confirm_url=_confirm_url(token),
            purpose=VERIFY_PURPOSE,
            policy=policy,
        )
        if pg_queued is None:
            current.save(update_fields=["token_hash", "expires_at", "send_count", "last_sent_at"])
            _send_verify_mail(current, token, policy=policy)
    # Keep caller's token_hash untouched so stale-token snapshots cannot bypass token checks.
    intent.expires_at = current.expires_at
    intent.send_count = current.send_count
    intent.last_sent_at = current.last_sent_at
    return SENT


def decline(intent: PendingIntent) -> bool:
    """The address owner says "this wasn't me": discard the request, create nothing."""

    with transaction.atomic():
        intent = _locked_link_intent(intent)
        if intent.completed_at is not None:
            return False
        intent.delete()
    return True


def intent_for_token(token: str, *, prepare_course: bool = False) -> PendingIntent | None:
    """The intent an emailed link names.

    The confirm route reads the standby until its first write
    (``DB_REPLICA_UNTIL_WRITE_URL_NAMES``); a link clicked before the standby
    replayed the submit that issued it is looked up again on the primary
    before the page says the link is unknown (intake 3ce11420).
    """

    if not token:
        return None
    token_hash = _token_hash(token)
    if prepare_course:
        using = router.db_for_read(PendingIntent)
        if pg_writes.is_postgres(using):
            from core.request_cache import current_memo

            lookup = pg_writes.pg_token_lookup(token_hash, using=using)
            if lookup.intent is None and _reads_standby():
                lookup = pg_writes.pg_token_lookup(token_hash, using=DEFAULT_DB_ALIAS)
            memo = current_memo()
            if memo is not None and lookup.intent is not None:
                if lookup.course is not None:
                    _seed_course_context(memo, *lookup.course)
                if lookup.event_loaded:
                    ev_id = int((lookup.intent.context or {})["event"])
                    memo[("onboarding.event.fresh", ev_id)] = lookup.event
                    if lookup.event is not None:
                        memo[("onboarding.event", ev_id)] = lookup.event
                if lookup.series_loaded:
                    s_id = int((lookup.intent.context or {})["series"])
                    memo[("onboarding.series.fresh", s_id)] = lookup.series
                    memo[("onboarding.series", s_id)] = lookup.series
            return lookup.intent
    intent = PendingIntent.objects.filter(token_hash=token_hash).first()
    if intent is None and _reads_standby():
        intent = PendingIntent.objects.using(DEFAULT_DB_ALIAS).filter(token_hash=token_hash).first()
    return intent


def _reads_standby() -> bool:
    """Whether this request's reads go to the standby right now."""

    return router.db_for_read(PendingIntent) != DEFAULT_DB_ALIAS


def _locked_link_intent(intent: PendingIntent) -> PendingIntent:
    # A standby lookup can still see a token replaced by a resend, or a row
    # removed by a decline or purge. Only the current link can mutate it.
    # Hydrating ``user__learner_profile`` and the existence flags in this one
    # locked SELECT saves follow-up primary round trips on ``LearnerProfile``,
    # ``EmailAddress``, ``Enrollment`` and ``CourseRegistration``.
    from courses.models.cohort import CourseRegistration, Enrollment

    locked = (
        PendingIntent.objects.select_for_update(of=("self",))
        .select_related("user", "user__learner_profile")
        .annotate(
            _ob_user_verified=Exists(
                EmailAddress.objects.filter(
                    user_id=OuterRef("user_id"),
                    email__iexact=OuterRef("email_normalized"),
                    verified=True,
                )
            ),
            _ob_user_enrolled=Exists(
                Enrollment.objects.filter(student_id=OuterRef("user_id")),
            ),
            _ob_email_reg=Exists(
                CourseRegistration.objects.filter(email_normalized=OuterRef("email_normalized")),
            ),
            _ob_user_reg=Exists(
                CourseRegistration.objects.filter(user_id=OuterRef("user_id")),
            ),
        )
        .filter(pk=intent.pk, token_hash=intent.token_hash)
        .first()
    )
    if locked is None:
        raise IntentError("invalid")
    return locked


def is_usable(intent: PendingIntent | None, now: datetime | None = None) -> bool:
    now = now or timezone.now()
    return bool(intent is not None and intent.completed_at is None and intent.expires_at > now)


# ---- completing an intent -------------------------------------------------


@dataclass(frozen=True)
class _ResolvedAccount:
    user: Any
    created: bool
    newsletter_folded: bool = False
    has_enrollments: bool = True
    has_user_registrations: bool = True


def _mark_member_address_verified(user: Any, email: str) -> None:
    """One conditional ``UPDATE``; only an account without the address row adds it."""

    matching = EmailAddress.objects.filter(user=user, email__iexact=email).order_by("pk")
    if EmailAddress.objects.filter(pk=Subquery(matching.values("pk")[:1])).update(verified=True):
        return
    has_primary = EmailAddress.objects.filter(user=user, primary=True).exists()
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=not has_primary)


def _resolve_confirmed_email_account(
    email: str, *, fold_newsletter: bool, now: datetime, will_login: bool = False
) -> _ResolvedAccount:
    """Resolve or create the account for a proven address in minimal primary statements.

    Matches ``accounts.services.confirmed_accounts.account_for_confirmed_email``
    semantics while folding:
    * ``learner_profile`` hydration, ``EmailAddress`` state, ``Enrollment``
      presence, ``CourseRegistration`` presence, ``SurveyResponse`` pending
      certificate presence, and ``username`` base availability into one
      indexed UNION ``SELECT``;
    * explicit newsletter activation columns onto the new ``User`` ``INSERT``
      instead of a follow-up ``UPDATE``.
    """

    import re

    from django.contrib.auth import get_user_model
    from django.db.models.expressions import RawSQL

    from accounts.identity_values import normalize_account_email
    from accounts.services.confirmed_accounts import unique_username
    from accounts_ext.models import IdentityState
    from courses.models.cohort import CourseRegistration, Enrollment
    from courses.services.member_home_cache import note_user_created_in_request
    from surveys.models import SurveyResponse

    norm = normalize_account_email(email)
    if norm is None:
        raise IntentError("ambiguous")
    User = get_user_model()
    base = re.sub(r"[^a-z0-9._-]", "", norm.split("@", 1)[0].lower())[:120] or "member"
    user_table = User._meta.db_table
    user_pk = User._meta.pk.column
    user_email = User._meta.get_field("email").column
    user_username = User._meta.get_field("username").column
    address_table = EmailAddress._meta.db_table
    address_user = EmailAddress._meta.get_field("user").column
    address_email = EmailAddress._meta.get_field("email").column
    state_table = IdentityState._meta.db_table
    state_user = IdentityState._meta.get_field("user").column
    state_email = IdentityState._meta.get_field("normalized_email").column
    email_union = (
        f"SELECT {address_user} FROM {address_table}"
        f" WHERE UPPER({address_email}) = UPPER(%s)"
        f" UNION SELECT {user_pk} FROM {user_table}"
        f" WHERE UPPER({user_email}) = UPPER(%s)"
        f" UNION SELECT {state_user} FROM {state_table}"
        f" WHERE {state_email} = %s"
    )
    combined_union = (
        f"{email_union}"
        f" UNION SELECT {user_pk} FROM {user_table}"
        f" WHERE UPPER({user_username}) = UPPER(%s)"
    )
    rows = list(
        User.objects.select_related("learner_profile")
        .annotate(
            _ob_matched_email=Case(
                When(pk__in=RawSQL(email_union, (norm, norm, norm)), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
            _ob_addr_id=Subquery(
                EmailAddress.objects.filter(user_id=OuterRef("pk"), email__iexact=norm)
                .order_by("pk")
                .values("pk")[:1]
            ),
            _ob_addr_verified=Exists(
                EmailAddress.objects.filter(
                    user_id=OuterRef("pk"), email__iexact=norm, verified=True
                )
            ),
            _ob_has_primary=Exists(
                EmailAddress.objects.filter(user_id=OuterRef("pk"), primary=True)
            ),
            _ob_enrolled=Exists(Enrollment.objects.filter(student_id=OuterRef("pk"))),
            _ob_user_reg=Exists(CourseRegistration.objects.filter(user_id=OuterRef("pk"))),
            _ob_survey_cert=Exists(
                SurveyResponse.objects.filter(user_id=OuterRef("pk"), certificate_requested=True)
            ),
        )
        .filter(pk__in=RawSQL(combined_union, (norm, norm, norm, base)))
        .order_by("pk")
    )
    matches = [row for row in rows if row._ob_matched_email]
    if len(matches) > 1:
        raise IntentError("ambiguous")
    if matches:
        user = matches[0]
        if not user._ob_addr_verified:
            addr_id = user._ob_addr_id
            if addr_id is None:
                EmailAddress.objects.create(
                    user=user,
                    email=norm,
                    verified=True,
                    primary=not bool(user._ob_has_primary),
                )
            elif user._ob_survey_cert:
                address = EmailAddress.objects.filter(pk=addr_id).first()
                if address is not None and not address.verified:
                    address.verified = True
                    address.save(update_fields=["verified"])
            else:
                EmailAddress.objects.filter(pk=addr_id).update(verified=True)
        return _ResolvedAccount(
            user=user,
            created=False,
            newsletter_folded=False,
            has_enrollments=bool(user._ob_enrolled),
            has_user_registrations=bool(user._ob_user_reg),
        )
    username_taken = any((row.username or "").lower() == base.lower() for row in rows)
    username = unique_username(f"{base}-{secrets.token_hex(3)}") if username_taken else base
    new_user = User(email=norm, username=username, first_name="")
    new_user.set_unusable_password()
    if fold_newsletter:
        newsletter_consent._activate(new_user, now, NEWSLETTER_SOURCE)
    if will_login:
        new_user.last_login = now
    new_user.save()
    if will_login:
        new_user._dtc_last_login_written = True  # type: ignore[attr-defined]
    note_user_created_in_request(new_user.pk)
    EmailAddress.objects.create(user=new_user, email=norm, verified=True, primary=True)
    return _ResolvedAccount(
        user=new_user,
        created=True,
        newsletter_folded=fold_newsletter,
        has_enrollments=False,
        has_user_registrations=False,
    )


def _resolve_account(
    intent: PendingIntent,
    *,
    handler: ActionHandler,
    proven: bool,
    now: datetime,
    will_login: bool = False,
) -> _ResolvedAccount:
    if intent.user_id is not None:
        user = intent.user
        if user is None or normalized(user.email) != intent.email_normalized:
            # The account address changed after the link was sent: the new
            # address has to be verified on its own.
            raise IntentError("changed")
        if proven and not getattr(intent, "_ob_user_verified", False):
            _mark_member_address_verified(user, intent.email_normalized)
        state = getattr(user, _MEMBER_STATE_ATTR, None)
        has_enrollments = (
            bool(getattr(intent, "_ob_user_enrolled", True))
            if hasattr(intent, "_ob_user_enrolled")
            else (state.has_enrollments if isinstance(state, MemberState) else True)
        )
        has_user_regs = (
            bool(getattr(intent, "_ob_user_reg", True))
            if hasattr(intent, "_ob_user_reg")
            else (state.has_user_registrations if isinstance(state, MemberState) else True)
        )
        return _ResolvedAccount(
            user=user,
            created=False,
            newsletter_folded=False,
            has_enrollments=has_enrollments,
            has_user_registrations=has_user_regs,
        )
    fold_newsletter = bool(
        proven and intent.newsletter_consent and not handler.owns_newsletter_consent
    )
    return _resolve_confirmed_email_account(
        intent.email_normalized,
        fold_newsletter=fold_newsletter,
        now=now,
        will_login=will_login,
    )


def _confirm_address(intent: PendingIntent, now: datetime) -> dict[str, Any]:
    """The click is one of our confirmation links: the address is confirmed.

    The first-touch state (``courses.services.email_verification``) is what
    the event, course and worksheet services ask, so they register a proven
    address at once; whatever else waited on the address (an event seat, a
    course sign-up) is confirmed with it, as any of our links does.
    """

    from courses.services import email_verification

    return email_verification.confirm_address(
        intent.email_normalized,
        method=email_verification.EmailVerification.Method.ONBOARDING_LINK,
        now=now,
    )


def _apply_newsletter(
    user: Any,
    intent: PendingIntent,
    handler: ActionHandler,
    *,
    proven: bool,
    now: datetime,
    newsletter_folded: bool = False,
) -> None:
    """Only an explicit tick subscribes; a Relay opt-out always wins.

    A handler that owns the consent (the newsletter's list signup, the
    download's interest signup) pushes it through its own one pipeline, so
    the engine adds nothing.  Otherwise the account records the tick and the
    push after commit first checks Relay for an opt-out
    (``newsletter_consent.activate_signup_consent``).  A member's own tick on
    an account whose address was never clicked still gets the
    ``newsletter-confirm`` email first (no push before that click).
    """

    if not intent.newsletter_consent or handler.owns_newsletter_consent:
        return
    if newsletter_folded:
        from accounts.services.newsletter_relay import queue_account_consent_checked

        queue_account_consent_checked(user)
        return
    if user.newsletter_subscribed:
        return
    if proven:
        newsletter_consent.activate_signup_consent(user, source=NEWSLETTER_SOURCE, now=now)
        return
    state = getattr(user, _MEMBER_STATE_ATTR, None)
    already_confirmed = (
        state.email_signup_confirmed(user)
        if isinstance(state, MemberState)
        else newsletter_consent.email_signup_already_confirmed(user)
    )
    if already_confirmed:
        newsletter_consent.activate_signup_consent(user, source=NEWSLETTER_SOURCE, now=now)
    elif newsletter_consent.newsletter_state(user) == newsletter_consent.STATE_OFF:
        # Pending until its own emailed link; nothing reaches Relay before it.
        newsletter_consent.record_signup_email_choice(
            user,
            subscribe=True,
            now=now,
            source=NEWSLETTER_SOURCE,
            already_confirmed=False,
        )


def _send_followup(intent: PendingIntent) -> None:
    """Queue the one follow-up email as one job row, written with the intent.

    The worker builds and records it (``send_followup_mail``), so a Slack
    completion holds the Slack graph lock across one INSERT, not across the
    delivery's reads and writes (intake 3ce11420).
    """

    from .jobs import queue_followup

    queue_followup(intent.pk)


def send_followup_mail(intent_id: int) -> str:
    """The worker half of ``_send_followup``: record the follow-up delivery.

    Keyed per intent (``onboarding-completed:<intent>``), so a retried job
    replays the first delivery and never sends twice.
    """

    intent = (
        PendingIntent.objects.select_related("user")
        .filter(pk=intent_id, completed_at__isnull=False)
        .first()
    )
    if intent is None:
        return "skipped"
    handler = get_handler(intent.action)
    if handler is None:
        return "skipped"
    result_url = intent.result_url
    if result_url.startswith("/"):
        result_url = f"{site_url()}{result_url}"
    if handler.kind == "slack":
        # The Join button opens the request itself: it is the only link.
        result_url = ""
        slack_url = slack_request_url()
    else:
        # Any other action's Join button opens the Join Slack section of
        # /slack, where the person completes their profile to request access.
        slack_url = slack_join_url()
    with transaction.atomic():
        queue_mail(
            purpose=FOLLOWUP_PURPOSE,
            to=intent.email_normalized,
            context={
                "result_message": intent.result_message,
                "result_url": result_url,
                "result_label": handler.result_label or "See it on DataTalks.Club",
                "slack_url": slack_url,
                # Block-tag-only flag: the Slack request's own wording.
                "slack_request": handler.kind == "slack",
            },
            idempotency_key=mail_idempotency_key(FOLLOWUP_PURPOSE, str(intent.pk)),
            category="account",
            user=intent.user,
        )
    return "sent"


@contextmanager
def _profile_and_registration_fastpaths(
    user: Any,
    *,
    created: bool,
    has_enrollments: bool,
    seed_empty_registrations: bool,
) -> Iterator[None]:
    """Skip wasted leaderboard rescans (when 0 enrollments) and duplicate registration reads."""

    from core.request_cache import current_memo
    from courses.services.member_home_cache import _CREATED_USER_IDS_KEY

    memo = current_memo()
    added_skip = False
    reg_memo_key: str | None = None
    if memo is not None and getattr(user, "pk", None) is not None:
        if not created and not has_enrollments:
            created_set = memo.setdefault(_CREATED_USER_IDS_KEY, set())
            if user.pk not in created_set:
                created_set.add(user.pk)
                added_skip = True
        if seed_empty_registrations:
            email_norm = normalized(getattr(user, "email", "") or "")
            candidate_key = f"courses.viewer_registrations:{user.pk}:{email_norm}"
            if candidate_key not in memo:
                memo[candidate_key] = []
                reg_memo_key = candidate_key
    try:
        yield
    finally:
        if memo is not None:
            if added_skip:
                created_ids = memo.get(_CREATED_USER_IDS_KEY)
                if isinstance(created_ids, set):
                    created_ids.discard(user.pk)
            if reg_memo_key is not None and memo.get(reg_memo_key) == []:
                memo.pop(reg_memo_key, None)


def complete_intent(
    intent: PendingIntent,
    *,
    proven: bool = True,
    now: datetime | None = None,
    will_login: bool = False,
) -> Completion:
    """Run the requested action once; a repeat returns the first result.

    ``proven`` is an emailed confirmation click (the address is verified now);
    ``False`` is a signed-in member whose account address was verified
    before.  Raises ``IntentError`` (``expired``, ``changed``, ``ambiguous``)
    when the intent cannot complete.
    """

    now = now or timezone.now()
    handler = _handler(intent.action)
    # What the handler reads before it writes (a course's campaign and page)
    # is read here, on the standby (or process TTL cache), before the
    # transaction (intake 3ce11420), along with the observability schema
    # version and the relay dry-run flag.
    _warm_confirm_reads(intent)
    handler.prepare(intent)
    _begin_cache_batch()
    try:
        with transaction.atomic():
            if proven and pg_writes.is_postgres():
                prep: pg_writes.PgConfirmPrep | pg_writes.PgMemberCompleted | None = None
                if (
                    handler.kind == "course"
                    and intent.user_id is None
                    and not clean_partner_code((intent.context or {}).get(PARTNER_CODE_KEY))
                ):
                    prep, fast_done = pg_writes.try_pg_confirm_course_single_cte(
                        intent,
                        handler=handler,
                        now=now,
                        will_login=will_login,
                        newsletter_source=NEWSLETTER_SOURCE,
                    )
                    if fast_done is not None:
                        done_intent, new_user, _result = fast_done
                        transaction.on_commit(
                            lambda: logger.info(
                                "onboarding_intent_completed",
                                extra={
                                    "intent_id": done_intent.pk,
                                    "action": done_intent.action,
                                    "user_id": new_user.pk,
                                },
                            ),
                            robust=True,
                        )
                        completion = Completion(done_intent, new_user, True, False)
                        prep = None
                    else:
                        completion = None  # type: ignore[assignment]
                else:
                    completion = None  # type: ignore[assignment]
                if completion is None:
                    if prep is None:
                        prep = pg_writes.pg_lock_and_prepare_confirm(
                            intent,
                            handler=handler,
                            now=now,
                            newsletter_source=NEWSLETTER_SOURCE,
                        )
                    assert prep is not None
                    if isinstance(prep, pg_writes.PgMemberCompleted):
                        _log_completed_on_commit(prep.intent, prep.user)
                        completion = Completion(prep.intent, prep.user, False, False)
                    elif prep.already_done:
                        completion = Completion(prep.intent, prep.intent.user, False, True)
                    elif prep.expired:
                        raise IntentError("expired")
                    elif prep.changed:
                        raise IntentError("changed")
                    elif prep.ambiguous:
                        raise IntentError("ambiguous")
                    else:
                        completion = _complete(
                            prep.intent,
                            handler,
                            proven=proven,
                            now=now,
                            will_login=will_login,
                            pg_prep=prep,
                        )
            else:
                intent = _locked_link_intent(intent)
                if intent.completed_at is not None:
                    completion = Completion(intent, intent.user, False, True)
                elif intent.expires_at <= now:
                    raise IntentError("expired")
                else:
                    completion = _complete(
                        intent, handler, proven=proven, now=now, will_login=will_login
                    )
    except pg_writes.ConcurrentMemberConfirmation:
        # The atomic block rolled back all effects. Retry once with a fresh
        # primary read and the conventional path, which cannot raise this signal.
        from copy import copy

        _discard_cache_batch()
        retry = copy(intent)
        delattr(retry, "_ob_member_snapshot")
        return complete_intent(retry, proven=proven, now=now, will_login=will_login)
    except Exception:
        _discard_cache_batch()
        raise
    _flush_cache_batch(
        confirmed_user_id=completion.intent.user_id
        if proven and not completion.created_account and not completion.already_done
        else None
    )
    return completion


def _log_completed_on_commit(intent: PendingIntent, user: Any) -> None:
    transaction.on_commit(
        lambda: logger.info(
            "onboarding_intent_completed",
            extra={
                "intent_id": intent.pk,
                "action": intent.action,
                "user_id": user.pk,
            },
        ),
        robust=True,
    )


def _complete(
    intent: PendingIntent,
    handler: ActionHandler,
    *,
    proven: bool,
    now: datetime,
    will_login: bool = False,
    pg_prep: pg_writes.PgConfirmPrep | None = None,
    session_fold: pg_writes.PgSessionFold | None = None,
) -> Completion:
    """Complete an intent this transaction holds (locked, or created in it)."""

    import re

    from accounts.services.confirmed_accounts import unique_username
    from accounts.services.newsletter_relay import queue_account_consent_checked
    from core.page_cache import count_mark_deferred
    from courses.services.registration_flow import batch_job_intents

    if intent.user_id is not None:
        bound_user = intent.user
        if bound_user is None or normalized(bound_user.email) != intent.email_normalized:
            raise IntentError("changed")
    _begin_cache_batch()
    cascaded_registrations = False
    cascaded_seats = False
    has_partner = bool(clean_partner_code((intent.context or {}).get(PARTNER_CODE_KEY)))
    session_folded = False
    try:
        with batch_job_intents():
            if pg_prep is not None:
                # Phase 1 PostgreSQL CTE already locked PendingIntent, confirmed
                # EmailVerification, checked cascades, resolved account, and
                # conditionally updated EmailAddress + newsletter consent.
                if pg_prep.has_wait_reg or pg_prep.has_wait_pcr or pg_prep.has_wait_seat:
                    cascaded = _confirm_address(intent, now)
                    cascaded_registrations = bool(
                        cascaded.get("registrations") or cascaded.get("pendings")
                    )
                    cascaded_seats = bool(cascaded.get("event_registrations"))
                intent.verified_at = now
                intent._ob_has_slack_app = pg_prep.has_slack_application  # type: ignore[attr-defined]
                if pg_prep.user is not None:
                    user = pg_prep.user
                    created = False
                    if pg_prep.queue_survey_certificate:
                        from surveys.respondents import queue_pending_certificates

                        transaction.on_commit(
                            partial(queue_pending_certificates, user.pk), robust=True
                        )
                    if not has_partner:
                        if (
                            handler.kind == "course"
                            and not pg_prep.has_campaign_registration
                            and not cascaded_registrations
                        ):
                            cte_done = pg_writes.try_pg_complete_course_cte(
                                intent=intent,
                                user=user,
                                create_user=False,
                                username="",
                                proven=True,
                                now=now,
                                will_login=will_login,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=False,
                                queue_newsletter_job=pg_prep.newsletter_activated_in_cte,
                                lock_address_in_cte=False,
                                has_enrollments=pg_prep.has_enrollments,
                                has_public_enrollments=pg_prep.has_public_enrollments,
                            )
                            if cte_done is not None:
                                user, _result = cte_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False)
                        elif (
                            handler.kind == "event"
                            and not pg_prep.has_event_registration
                            and not cascaded_seats
                        ):
                            with count_mark_deferred():
                                ev_done = pg_writes.try_pg_complete_event_cte(
                                    intent=intent,
                                    user=user,
                                    create_user=False,
                                    username="",
                                    proven=True,
                                    now=now,
                                    will_login=will_login,
                                    newsletter_source=NEWSLETTER_SOURCE,
                                    activate_newsletter_in_cte=False,
                                    queue_newsletter_job=pg_prep.newsletter_activated_in_cte,
                                    lock_address_in_cte=False,
                                    has_enrollments=pg_prep.has_enrollments,
                                    has_public_enrollments=pg_prep.has_public_enrollments,
                                )
                            if ev_done is not None:
                                user, _result, _folded = ev_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False)
                        elif handler.kind == "series" and not cascaded_seats:
                            ser_done = pg_writes.try_pg_complete_series_cte(
                                intent=intent,
                                user=user,
                                create_user=False,
                                username="",
                                proven=True,
                                now=now,
                                will_login=will_login,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=False,
                                queue_newsletter_job=pg_prep.newsletter_activated_in_cte,
                                has_enrollments=pg_prep.has_enrollments,
                                has_public_enrollments=pg_prep.has_public_enrollments,
                            )
                            if ser_done is not None:
                                user, _result, _folded = ser_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False)
                        elif handler.kind == "newsletter":
                            nl_done = pg_writes.try_pg_complete_newsletter_cte(
                                intent=intent,
                                user=user,
                                create_user=False,
                                username="",
                                proven=True,
                                now=now,
                                will_login=will_login,
                                has_enrollments=pg_prep.has_enrollments,
                                has_public_enrollments=pg_prep.has_public_enrollments,
                            )
                            if nl_done is not None:
                                user, _result, _folded = nl_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False)
                        elif handler.kind == "slack" and not pg_prep.has_slack_application:
                            sl_done = pg_writes.try_pg_complete_slack_cte(
                                intent=intent,
                                user=user,
                                create_user=False,
                                username="",
                                proven=True,
                                now=now,
                                will_login=will_login,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=False,
                                queue_newsletter_job=pg_prep.newsletter_activated_in_cte,
                                has_enrollments=pg_prep.has_enrollments,
                                has_public_enrollments=pg_prep.has_public_enrollments,
                            )
                            if sl_done is not None:
                                user, _result = sl_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False)
                    if pg_prep.newsletter_activated_in_cte:
                        queue_account_consent_checked(user)
                    resolved = _ResolvedAccount(
                        user=user,
                        created=False,
                        newsletter_folded=pg_prep.newsletter_activated_in_cte,
                        has_enrollments=pg_prep.has_enrollments,
                        has_user_registrations=pg_prep.has_user_registrations,
                    )
                else:
                    # Brand-new account on PostgreSQL confirm
                    norm = intent.email_normalized
                    base = (
                        re.sub(r"[^a-z0-9._-]", "", norm.split("@", 1)[0].lower())[:120] or "member"
                    )
                    username = (
                        unique_username(f"{base}-{secrets.token_hex(3)}")
                        if pg_prep.username_taken
                        else base
                    )
                    fold_newsletter = bool(
                        intent.newsletter_consent and not handler.owns_newsletter_consent
                    )
                    if not has_partner:
                        if (
                            handler.kind == "course"
                            and not pg_prep.has_campaign_registration
                            and not cascaded_registrations
                        ):
                            cte_done = pg_writes.try_pg_complete_course_cte(
                                intent=intent,
                                user=None,
                                create_user=True,
                                username=username,
                                proven=True,
                                now=now,
                                will_login=will_login,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=fold_newsletter,
                                queue_newsletter_job=fold_newsletter,
                                lock_address_in_cte=False,
                                has_enrollments=False,
                            )
                            if cte_done is not None:
                                user, _result = cte_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, True, False)
                        elif (
                            handler.kind == "event"
                            and not pg_prep.has_event_registration
                            and not cascaded_seats
                        ):
                            with count_mark_deferred():
                                ev_done = pg_writes.try_pg_complete_event_cte(
                                    intent=intent,
                                    user=None,
                                    create_user=True,
                                    username=username,
                                    proven=True,
                                    now=now,
                                    will_login=will_login,
                                    newsletter_source=NEWSLETTER_SOURCE,
                                    activate_newsletter_in_cte=fold_newsletter,
                                    queue_newsletter_job=fold_newsletter,
                                    lock_address_in_cte=False,
                                    has_enrollments=False,
                                )
                            if ev_done is not None:
                                user, _result, _folded = ev_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, True, False)
                        elif handler.kind == "series" and not cascaded_seats:
                            ser_done = pg_writes.try_pg_complete_series_cte(
                                intent=intent,
                                user=None,
                                create_user=True,
                                username=username,
                                proven=True,
                                now=now,
                                will_login=will_login,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=fold_newsletter,
                                queue_newsletter_job=fold_newsletter,
                                has_enrollments=False,
                            )
                            if ser_done is not None:
                                user, _result, _folded = ser_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, True, False)
                        elif handler.kind == "newsletter":
                            nl_done = pg_writes.try_pg_complete_newsletter_cte(
                                intent=intent,
                                user=None,
                                create_user=True,
                                username=username,
                                proven=True,
                                now=now,
                                will_login=will_login,
                                has_enrollments=False,
                            )
                            if nl_done is not None:
                                user, _result, _folded = nl_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, True, False)
                        elif handler.kind == "slack":
                            sl_done = pg_writes.try_pg_complete_slack_cte(
                                intent=intent,
                                user=None,
                                create_user=True,
                                username=username,
                                proven=True,
                                now=now,
                                will_login=will_login,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=fold_newsletter,
                                queue_newsletter_job=fold_newsletter,
                                has_enrollments=False,
                            )
                            if sl_done is not None:
                                user, _result = sl_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, True, False)
                    # Fallback: create User + IdentityState + EmailAddress in 1 PostgreSQL CTE.
                    suppress_token = _suppress_all_cache.set(True)
                    try:
                        new_user = pg_writes.pg_create_confirmed_account(
                            email_normalized=norm,
                            username=username,
                            fold_newsletter=fold_newsletter,
                            now=now,
                            will_login=will_login,
                            newsletter_source=NEWSLETTER_SOURCE,
                        )
                    finally:
                        _suppress_all_cache.reset(suppress_token)
                    resolved = _ResolvedAccount(
                        user=new_user,
                        created=True,
                        newsletter_folded=fold_newsletter,
                        has_enrollments=False,
                        has_user_registrations=False,
                    )
                    user = resolved.user
                    created = True
                    _mark_new_user_skip(user.pk)
                    _note_new_account(user)
                    _seed_new_user_member_state(user)
                    _apply_newsletter(
                        user,
                        intent,
                        handler,
                        proven=proven,
                        now=now,
                        newsletter_folded=resolved.newsletter_folded,
                    )
            else:
                if (
                    not proven
                    and not has_partner
                    and intent.user_id is not None
                    and pg_writes.is_postgres()
                ):
                    at_once_user = intent.user
                    at_once_member = getattr(at_once_user, _MEMBER_STATE_ATTR, None)
                    email_matches_user = bool(
                        at_once_user is not None
                        and normalized(getattr(at_once_user, "email", "") or "")
                        == intent.email_normalized
                    )
                    wants_nl = bool(
                        at_once_user is not None
                        and intent.newsletter_consent
                        and not handler.owns_newsletter_consent
                        and not at_once_user.newsletter_subscribed
                    )
                    can_fold_nl = not wants_nl or (
                        isinstance(at_once_member, MemberState)
                        and at_once_member.email_signup_confirmed(at_once_user)
                    )
                    has_enr = bool(
                        isinstance(at_once_member, MemberState) and at_once_member.has_enrollments
                    )
                    has_pub_enr = bool(
                        isinstance(at_once_member, MemberState)
                        and at_once_member.has_public_enrollments
                    )
                    if email_matches_user and can_fold_nl:
                        if (
                            handler.kind == "course"
                            and isinstance(at_once_member, MemberState)
                            and at_once_member.course_campaign == intent.context.get("campaign")
                            and not at_once_member.has_campaign_registration
                        ):
                            cte_done = pg_writes.try_pg_complete_course_cte(
                                intent=intent,
                                user=at_once_user,
                                create_user=False,
                                username="",
                                proven=False,
                                now=now,
                                will_login=False,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=wants_nl,
                                queue_newsletter_job=wants_nl,
                                lock_address_in_cte=True,
                                has_enrollments=has_enr,
                                has_public_enrollments=has_pub_enr,
                            )
                            if cte_done is not None:
                                user, _result = cte_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False)
                        elif handler.kind == "event":
                            with count_mark_deferred():
                                ev_done = pg_writes.try_pg_complete_event_cte(
                                    intent=intent,
                                    user=at_once_user,
                                    create_user=False,
                                    username="",
                                    proven=False,
                                    now=now,
                                    will_login=False,
                                    newsletter_source=NEWSLETTER_SOURCE,
                                    activate_newsletter_in_cte=wants_nl,
                                    queue_newsletter_job=wants_nl,
                                    lock_address_in_cte=True,
                                    has_enrollments=has_enr,
                                    has_public_enrollments=has_pub_enr,
                                    session_fold=session_fold,
                                )
                            if ev_done is not None:
                                user, _result, folded = ev_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False, session_folded=folded)
                        elif handler.kind == "series":
                            ser_done = pg_writes.try_pg_complete_series_cte(
                                intent=intent,
                                user=at_once_user,
                                create_user=False,
                                username="",
                                proven=False,
                                now=now,
                                will_login=False,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=wants_nl,
                                queue_newsletter_job=wants_nl,
                                has_enrollments=has_enr,
                                has_public_enrollments=has_pub_enr,
                                session_fold=session_fold,
                            )
                            if ser_done is not None:
                                user, _result, folded = ser_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False, session_folded=folded)
                        elif handler.kind == "newsletter":
                            nl_done = pg_writes.try_pg_complete_newsletter_cte(
                                intent=intent,
                                user=at_once_user,
                                create_user=False,
                                username="",
                                proven=False,
                                now=now,
                                will_login=False,
                                has_enrollments=has_enr,
                                has_public_enrollments=has_pub_enr,
                                session_fold=session_fold,
                            )
                            if nl_done is not None:
                                user, _result, folded = nl_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False, session_folded=folded)
                        elif handler.kind == "slack" and (
                            not isinstance(at_once_member, MemberState)
                            or not at_once_member.has_slack_application
                        ):
                            sl_done = pg_writes.try_pg_complete_slack_cte(
                                intent=intent,
                                user=at_once_user,
                                create_user=False,
                                username="",
                                proven=False,
                                now=now,
                                will_login=False,
                                newsletter_source=NEWSLETTER_SOURCE,
                                activate_newsletter_in_cte=wants_nl,
                                queue_newsletter_job=wants_nl,
                                has_enrollments=has_enr,
                                has_public_enrollments=has_pub_enr,
                            )
                            if sl_done is not None:
                                user, _result = sl_done
                                _log_completed_on_commit(intent, user)
                                return Completion(intent, user, False, False)
                if proven:
                    cascaded = _confirm_address(intent, now)
                    cascaded_registrations = bool(
                        cascaded.get("registrations") or cascaded.get("pendings")
                    )
                    # The address row is locked by this transaction now; the handler
                    # does not lock it again.
                    intent.verified_at = now
                else:
                    intent.verified_at = None
                suppress_token = _suppress_all_cache.set(True)
                try:
                    resolved = _resolve_account(
                        intent, handler=handler, proven=proven, now=now, will_login=will_login
                    )
                finally:
                    _suppress_all_cache.reset(suppress_token)
                user = resolved.user
                created = resolved.created
                if created:
                    _mark_new_user_skip(user.pk)
                    _note_new_account(user)
                    _seed_new_user_member_state(user)
                _apply_newsletter(
                    user,
                    intent,
                    handler,
                    proven=proven,
                    now=now,
                    newsletter_folded=resolved.newsletter_folded,
                )
            member = getattr(user, _MEMBER_STATE_ATTR, None)
            no_email_regs = (
                (hasattr(intent, "_ob_email_reg") and not getattr(intent, "_ob_email_reg", True))
                if proven
                else (isinstance(member, MemberState) and not member.has_email_registrations)
            )
            known_zero_regs = bool(
                no_email_regs
                and not resolved.has_user_registrations
                and not cascaded_registrations
                and normalized(getattr(user, "email", "") or "") == intent.email_normalized
            )
            with _profile_and_registration_fastpaths(
                user,
                created=created,
                has_enrollments=resolved.has_enrollments,
                seed_empty_registrations=known_zero_regs,
            ):
                result = handler.complete(user, intent)
                _save_profile_step(user, intent)
            intent.user = user
            intent.completed_at = now
            intent.result_url = result.url[:500]
            intent.result_message = result.message[:500]
            intent.entrance = {}
            intent.answers = {}
            if not has_partner:
                finished_pg, session_folded = pg_writes.pg_finish_intent_and_jobs(
                    intent, followup=result.followup, session_fold=session_fold
                )
            else:
                finished_pg = False
            if not finished_pg:
                if intent.pk is None:
                    intent.save()
                else:
                    intent.save(
                        update_fields=[
                            "user",
                            "completed_at",
                            "verified_at",
                            "result_url",
                            "result_message",
                            "entrance",
                            "answers",
                        ]
                    )
                run_partner_hooks(user, intent)
                if result.followup:
                    _send_followup(intent)
    except Exception:
        _discard_cache_batch()
        raise
    _log_completed_on_commit(intent, user)
    return Completion(intent, user, created, False, session_folded=session_folded)


def _save_profile_step(user: Any, intent: PendingIntent) -> None:
    """Save the questionnaire's profile details on the account's own profile.

    A signed-out start for an existing account only fills fields the profile
    leaves empty: anyone can type someone else's address. It runs after the
    handler, which may create the profile row itself (a course registration)
    in one ``INSERT``.  The Slack request's handler completes the profile
    itself; an intent started before the profile step carries nothing here.

    The course and download handlers already carry these values in their own
    profile write, so this is usually a no-op that costs no query (the
    profile rides the user's cached relation).
    """

    from slack_access.request_details import PROFILE_FIELDS, save_profile

    entrance = intent.entrance or {}
    values = {name: entrance[name] for name in PROFILE_FIELDS if name in entrance}
    if not str(values.get("about_me") or "").strip():
        return
    save_profile(user, values, fill_only=intent.user_id is None)
    forget_member_state(user)


def _note_new_account(user: Any) -> None:
    """An account made in this transaction has no learner profile row yet.

    Cached as absent, so a handler that fills the profile writes it with one
    ``INSERT`` instead of reading for it first.
    """

    from courses.models.learner_profile import LearnerProfile

    LearnerProfile.user.field.remote_field.set_cached_value(user, None)
