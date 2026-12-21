"""The ``course`` action: a registration (or an application) for a course.

The course page's registration section (``courses.views.registration_panel``)
validates its own form -- the profile, the campaign's questions, the
newsletter box -- and carries the answers here with the campaign, a
remembered personal invite (``?ref=``) and a cross-sell link source.  Once
the address is confirmed the registration is made by the course's own
service, ``courses.services.registration_flow.register_confirmed_address``,
the one the new visitor's emailed link has always used: the profile is
filled, an application campaign's registration stays pending review, an
existing registration is kept, the cohort's event seats and the contacts
push follow, and the course's "you're registered" email (with the Slack
button) is the one follow-up.  The invite credits its inviter
(``referred_by``) under the invite links' own rules.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from ..models import PendingIntent
from ..registry import CompletionResult, HandlerBase, PageCopy

CAMPAIGN_KEY = "campaign"
#: A remembered invite visit: ``{"registration": <inviter id>, "at": <epoch>}``.
INVITE_KEY = "ref"
#: The cross-sell link source (``courses.services.cross_sell.LINK_SOURCES``).
SOURCE_KEY = "source"


@dataclass(frozen=True)
class VerificationOffer:
    """Only the public campaign fields used to validate and name a mail link."""

    slug: str
    title: str
    requires_approval: bool
    current_course_id: int | None


def verification_offers(slug: str) -> Any:
    from django.db.models.functions import Coalesce, JSONObject

    from courses.models.cohort import RegistrationCampaign

    return (
        RegistrationCampaign.objects.filter(slug=slug, is_active=True)
        .order_by()
        .annotate(
            _offer=JSONObject(
                slug="slug",
                title=Coalesce("current_course__course__title", "title"),
                requires_approval="requires_approval",
                current_course_id="current_course_id",
            )
        )
    )


def remember_member_offer(user: Any, slug: str) -> None:
    """Keep the campaign projection only in the authenticated request."""
    from core.request_cache import current_memo

    if not hasattr(user, "_ob_offer"):
        return
    offer = user._ob_offer
    del user._ob_offer
    memo = current_memo()
    if memo is not None:
        memo[(VerificationOffer, user.pk, user._state.db, slug)] = offer


def prepare_verification_offer(slug: str, user: Any, purpose: str) -> None:
    """Keep title and email policy reads together on a guest or member submit."""
    from django.db import router

    from core.db_router import request_has_written
    from core.mail_preflight import mail_annotations, remember_preflight
    from core.request_cache import current_memo
    from courses.models.cohort import RegistrationCampaign

    memo = current_memo()
    if memo is None:
        return
    if user is None:
        row = verification_offers(slug).annotate(**mail_annotations(purpose)).only("pk").first()
        if row is None:
            raise ValidationError("Registration for this course is closed.")
        remember_preflight(row, purpose, guest=True)
        offer = row._offer
    elif not request_has_written():
        using = router.db_for_read(RegistrationCampaign)
        key = (VerificationOffer, user.pk, using, slug)
        if key not in memo:
            return
        offer = memo.pop(key)
        if offer is None:
            raise ValidationError("Registration for this course is closed.")
    else:
        return
    if offer and offer["slug"] == slug:
        memo[(VerificationOffer, slug)] = VerificationOffer(**offer)


def verification_offer(context: Mapping[str, Any]) -> VerificationOffer | None:
    from core.request_cache import current_memo

    memo = current_memo()
    slug = context.get(CAMPAIGN_KEY)
    if memo is not None and isinstance(slug, str):
        return memo.get((VerificationOffer, slug))
    return None


def _campaign(context: Mapping[str, Any]) -> Any:
    """The active campaign the context names, read once per request.

    ``validate``, ``describe``, ``prepare``, ``complete`` and ``on_finish``
    all ask for it; a submit and a confirm read it twice or three times on
    the primary before (intake 3ce11420).
    """

    from core.request_cache import memoized
    from courses.models.cohort import RegistrationCampaign

    slug = context.get(CAMPAIGN_KEY)
    if not isinstance(slug, str) or not slug:
        raise ValidationError("Choose a course to register for.")
    campaign = memoized(
        ("onboarding.course.campaign", slug),
        lambda: (
            RegistrationCampaign.objects.select_related("current_course", "current_course__course")
            .filter(slug=slug, is_active=True)
            .first()
        ),
    )
    if campaign is None:
        raise ValidationError("Registration for this course is closed.")
    return campaign


def _registration_memo_key(campaign: Any, user_id: Any) -> tuple[str, Any, Any]:
    return ("onboarding.course.registration", campaign.pk, user_id)


def _course_title(campaign: Any) -> str:
    if isinstance(campaign, VerificationOffer):
        return campaign.title
    cohort = campaign.current_course
    if cohort is not None and cohort.course_id:
        return str(cohort.course.title)
    return str(campaign.title)


def course_page_path(campaign: Any) -> str:
    """The page whose ``#register`` section hosts the campaign."""

    from courses.services.registration_campaigns import hosting_family

    family = hosting_family(campaign)
    if family is not None:
        return reverse("course_family", kwargs={"course_slug": family.slug})
    return reverse("registration_campaign", args=[campaign.slug])


def member_confirmation_redirect(request: Any, intent: PendingIntent) -> Any:
    """The owner sees their registration by user id. Only anonymous readers
    need the registration id saved in the session.
    """
    from django.shortcuts import redirect

    from courses.views.registration_panel import FLASH_CONFIRMED, _set_flash_cookie

    try:
        campaign = _campaign(intent.context or {})
    except ValidationError:
        return None
    response = redirect(intent.result_url)
    _set_flash_cookie(response, request, campaign, FLASH_CONFIRMED)
    return response


class CourseHandler(HandlerBase):
    kind = "course"
    title = "register for a DataTalks.Club course"
    return_to_result = True
    result_label = "Open the course page"
    requires_context = True
    requires_confirmed_address = True

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]:
        from courses.services.cross_sell import LINK_SOURCES

        campaign = verification_offer(context) or _campaign(context)
        cleaned: dict[str, Any] = {CAMPAIGN_KEY: campaign.slug}
        invite = context.get(INVITE_KEY)
        if isinstance(invite, dict):
            try:
                cleaned[INVITE_KEY] = {
                    "registration": int(invite["registration"]),
                    "at": int(invite["at"]),
                }
            except (KeyError, TypeError, ValueError):
                pass
        source = context.get(SOURCE_KEY)
        if isinstance(source, str) and source in LINK_SOURCES.values():
            cleaned[SOURCE_KEY] = source
        return cleaned

    def describe(self, context: Mapping[str, Any]) -> str:
        from courses.services.registration_flow import (
            campaign_requires_approval,
            notify_only_sign_up,
        )

        campaign = verification_offer(context) or _campaign(context)
        if notify_only_sign_up(campaign):
            # MediaGen's next-edition sign-up (intake 86d65727): the one
            # verification mail names the interest, not an application.
            return f"hear about the next cohort of {_course_title(campaign)}"
        verb = "apply for" if campaign_requires_approval(campaign) else "register for"
        return f"{verb} {_course_title(campaign)}"

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy:
        from courses.services.registration_flow import campaign_requires_approval

        campaign = _campaign(context)
        application = campaign_requires_approval(campaign)
        return PageCopy(
            title=f"{'Apply for' if application else 'Register for'} {_course_title(campaign)}",
            lede=(
                "Add a short bio and any links you would like to share, then confirm "
                f"your email and your {self._sent(application)}. "
                "You can edit them later in Account settings."
            ),
            submit="Apply" if application else "Register",
        )

    @staticmethod
    def _sent(application: bool) -> str:
        return "application is sent" if application else "registration is saved"

    def prepare(self, intent: PendingIntent) -> None:
        """The campaign and its course page, read before the engine's transaction."""

        from event_registrants.signup_events import cohort_has_signup_events

        try:
            campaign = _campaign(intent.context or {})
        except ValidationError:
            return
        course_page_path(campaign)
        cohort_has_signup_events(campaign.current_course_id)

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        from core.request_cache import current_memo
        from courses.models.learner_profile import learner_profile_for
        from courses.services import registration_flow as flow
        from courses.services.email_verification import lock_address
        from courses.services.invite_links import attribute_remembered_invite

        context = intent.context or {}
        try:
            campaign = _campaign(context)
        except ValidationError:
            return CompletionResult(
                url=reverse("course_list"),
                message="Registration for this course has closed, so nothing was saved.",
            )
        page = course_page_path(campaign)
        title = _course_title(campaign)
        payload = {
            key: value
            for key, value in (intent.answers or {}).items()
            if key in flow.PAYLOAD_KEYS and key != "accepted_newsletter"
        }
        # The visitor's explicit newsletter tick; the engine applied it to the account.
        payload["accepted_newsletter"] = intent.newsletter_consent
        if intent.verified_at is None:
            # A member completing at once: take the address lock here.  A
            # proven click's engine already holds it (``confirm_address``).
            lock_address(intent.email_normalized)
        # One read (or none for an account made by this click): an account
        # without a profile row gets it in one INSERT, carrying the
        # questionnaire's own bio and links too, so the engine's profile step
        # finds nothing left to write.
        no_profile = learner_profile_for(user) is None
        from ..services import profile_step_values

        raw_source = context.get(SOURCE_KEY)
        source = raw_source if isinstance(raw_source, str) else ""
        completion = flow.register_confirmed_address(
            campaign,
            user,
            email=intent.email,
            payload=payload,
            now=timezone.now(),
            # The member's own answers, or an account with no profile yet;
            # a signed-out start never replaces what an account saved.
            overwrite_profile=intent.user_id is not None or no_profile,
            new_account=no_profile,
            apply_newsletter=False,
            profile_step=profile_step_values(intent),
            source=source,
        )
        registration = completion.registration
        memo = current_memo()
        if memo is not None:
            memo[_registration_memo_key(campaign, user.pk)] = registration
        if not completion.created_registration:
            return CompletionResult(
                url=f"{page}#register",
                message=f"You're already registered for {title}.",
            )
        if source and registration.source != source:
            registration.source = source
            registration.save(update_fields=["source"])
        attribute_remembered_invite(registration, context.get(INVITE_KEY))
        flow.record_submitted(registration, user=user)
        if flow.campaign_requires_approval(campaign):
            message = (
                f"Thanks, your application for {title} is in. We review every application "
                "and email you once it is reviewed."
            )
        else:
            message = f"You're registered for {title}. We emailed you the details."
        # The course's own "you're registered" email is the one follow-up.
        return CompletionResult(url=f"{page}#register", message=message, followup=False)

    def on_finish(self, request: Any, intent: PendingIntent) -> None:
        """The course page's section shows the registration this browser just made."""

        from core.request_cache import memoized
        from courses.models.cohort import CourseRegistration
        from courses.views.registration_panel import (
            FLASH_CONFIRMED,
            FLASH_CONFIRMED_VIA_RESULT,
            remember_completed,
            set_flash,
        )

        user_id = intent.user_id
        if user_id is None:
            return
        try:
            campaign = _campaign(intent.context or {})
        except ValidationError:
            return
        # The registration ``complete`` just made or found, in this request.
        registration = memoized(
            _registration_memo_key(campaign, user_id),
            lambda: (
                CourseRegistration.objects.filter(campaign=campaign, user_id=user_id)
                .order_by("-pk")
                .first()
            ),
        )
        if registration is None:
            return
        # A different browser account gets the offer on the onboarding
        # result before opening the course. Keep its confirmation heading.
        signed_in_owner = request.user.is_authenticated and request.user.pk == user_id
        flash = FLASH_CONFIRMED if signed_in_owner else FLASH_CONFIRMED_VIA_RESULT
        set_flash(request, campaign, flash)
        remember_completed(request, campaign, registration)
