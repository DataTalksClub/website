"""Self-paced learning between live cohorts, and the rollover into the next one.

Owner decision 2026-12-09: when a course family has no live cohort, a visitor
either registers for the upcoming cohort or starts self-paced -- with a
registration either way.  The registration form gains one box, checked by
default ("Do you want to be enrolled in the next cohort?", or "Tell me if a
live cohort is announced" for a self-paced-only course).

Storage:

* the ``CourseRegistration`` sits on the family's campaign with
  ``course=None`` (the campaign's "future/none" state) and ``rollover`` set
  from the box;
* a self-paced start adds an ``Enrollment`` in the family's self-paced cohort
  (``delivery_mode=self_paced``, ungraded practice only), so the course is
  under "Your courses" and the content can be read at once.  "Notify me"
  is the registration without that enrollment.

Rollover: opening a cohort on the campaign (``open_new_cohort`` and every
other path that saves ``current_course``) attaches the waiting rows with
``rollover`` on (``courses.services.registration_attach``; a row that said no
keeps waiting) and stamps the *confirmed* ones ``rolled_over_at``.  One job
(:func:`queue_rollover`) then creates their live enrollment (an application
campaign keeps a pending application instead) and sends "The <year> cohort is
announced" with a "Stay self-paced" link.  Running it twice changes nothing;
an unconfirmed row is attached as before but never enrolled or emailed.

Self-paced learners cannot submit graded work: :func:`practice_notice` is the
one rule the homework and project pages read.

The registration panel and the family page CTAs use :data:`INTENT_SELF_PACED`
/ :data:`INTENT_NOTIFY` (the form's hidden ``intent`` field; a submit button
named ``intent`` overrides it) and :func:`start_self_paced` for a one-click
signed-in start.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import Any

from django.conf import settings
from django.core import signing
from django.db import connection, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.ttl_cache import SharedTTLCache
from courses.genmedia_policy import CAMPAIGN_SLUG as GENMEDIA_CAMPAIGN_SLUG
from courses.models.cohort import (
    Cohort,
    Course,
    CourseRegistration,
    DeliveryMode,
    Enrollment,
    RegistrationCampaign,
)

logger = logging.getLogger(__name__)

INTENT_SELF_PACED = "self_paced"
INTENT_NOTIFY = "notify"
INTENTS = (INTENT_SELF_PACED, INTENT_NOTIFY)

ROLLOVER_LABEL = "Do you want to be enrolled in the next cohort?"
ROLLOVER_LABEL_SELF_PACED_ONLY = "Tell me if a live cohort is announced"

ROLLOVER_HANDLER = "courses.self_paced_rollover"
ROLLOVER_MAX_ATTEMPTS = 10
ROLLOVER_PURPOSE = "course-cohort-announced"
WELCOME_PURPOSE = "course-registered-self-paced"

#: Owner 2026-12-09: "don't change anything" on Production AI Agents for
#: Generative Media -- its waiting list is attached as before, never enrolled
#: or emailed by the rollover.
ROLLOVER_EXCLUDED_CAMPAIGNS = frozenset({GENMEDIA_CAMPAIGN_SLUG})

#: The "Stay self-paced" link in the rollover email keeps working this long.
OPT_OUT_TOKEN_MAX_AGE = timedelta(days=90)
#: Same signer as ``CourseRegistration.confirmation_management_token``.
_MANAGEMENT_SALT = "registration-email-management"


# -- the family's cohorts ----------------------------------------------------


def family_self_paced_cohort(family: Course | None) -> Cohort | None:
    """The family's open self-paced edition, newest first; ``None`` without one."""

    if family is None:
        return None
    return (
        Cohort.objects.filter(
            course=family,
            delivery_mode=DeliveryMode.SELF_PACED,
            visible=True,
            finished=False,
        )
        .select_related("course")
        .order_by("-year", "-id")
        .first()
    )


def families_with_self_paced_cohort(family_ids) -> set:
    """Which of ``family_ids`` have an open self-paced edition, in one query."""

    if not family_ids:
        return set()
    return set(
        Cohort.objects.filter(
            course_id__in=list(family_ids),
            delivery_mode=DeliveryMode.SELF_PACED,
            visible=True,
            finished=False,
        ).values_list("course_id", flat=True)
    )


def family_is_self_paced_only(family: Course | None) -> bool:
    """No live cohort is planned: the family's newest edition is self-paced."""

    if family is None:
        return False
    newest = (
        Cohort.objects.filter(course=family, visible=True)
        .order_by("-year", "-id")
        .values_list("delivery_mode", flat=True)
        .first()
    )
    return newest == DeliveryMode.SELF_PACED


def campaign_family(campaign: RegistrationCampaign) -> Course | None:
    from courses.services.registration_campaigns import campaign_family as resolve

    return resolve(campaign)


def offers_next_cohort_choice(campaign: RegistrationCampaign | None) -> bool:
    """The form asks the box (and carries an intent) only while no cohort is open."""

    return campaign is not None and campaign.current_course_id is None


def rollover_label(campaign: RegistrationCampaign) -> str:
    if family_is_self_paced_only(campaign_family(campaign)):
        return ROLLOVER_LABEL_SELF_PACED_ONLY
    return ROLLOVER_LABEL


def default_intent(campaign: RegistrationCampaign) -> str:
    """Self-paced when the family has a self-paced edition to start, else notify."""

    if family_self_paced_cohort(campaign_family(campaign)) is not None:
        return INTENT_SELF_PACED
    return INTENT_NOTIFY


def first_module_url(family: Course | None, cohort: Cohort | None = None) -> str:
    """Where "Start module 1" goes: the first shared module, else the cohort page."""

    if family is not None:
        from courses.models import SharedModule

        module = (
            SharedModule.objects.filter(
                curriculum__course=family, published=True, retired_at__isnull=True
            )
            .order_by("position", "id")
            .only("slug")
            .first()
        )
        if module is not None:
            return reverse("shared_module", args=[family.slug, module.slug])
    if cohort is not None and cohort.course_id:
        return reverse("cohort", args=[cohort.course.slug, cohort.identifier])
    return ""


# -- registering -------------------------------------------------------------


def is_stale_registration(registration: Any | None, campaign=None) -> bool:
    """A row for a past cohort on a campaign that now promotes none.

    Registering again resets it to "the next cohort" instead of failing on
    the (campaign, email) unique pair.
    """

    if registration is None:
        return False
    campaign = campaign if campaign is not None else registration.campaign
    return campaign.current_course_id is None and registration.course_id is not None


def _registration_status(campaign: RegistrationCampaign, cohort: Cohort | None) -> str:
    from courses.registration_wall import offer_requires_approval

    if offer_requires_approval(campaign, cohort):
        return CourseRegistration.Status.PENDING
    return CourseRegistration.Status.APPROVED


def reopen_registration(registration: CourseRegistration, *, rollover: bool) -> None:
    """Point a stale row at "the next cohort" again (no save)."""

    registration.course = None
    registration.rollover = bool(rollover)
    registration.rolled_over_at = None
    registration.status = _registration_status(registration.campaign, None)


def _account_for(registration: CourseRegistration):
    if registration.user_id:
        return registration.user
    from courses.services.registration_flow import _account_for_email

    return _account_for_email(registration.email_normalized)


def enroll_self_paced(registration: CourseRegistration) -> Enrollment | None:
    """The registration's account into the family's self-paced edition.

    Plain ORM (no enrollment-confirmation mail): the self-paced welcome email
    is that confirmation.  ``None`` without an account or a self-paced edition.
    """

    user = _account_for(registration)
    cohort = family_self_paced_cohort(campaign_family(registration.campaign))
    if user is None or cohort is None:
        return None
    enrollment, _created = Enrollment.objects.get_or_create(student=user, course=cohort)
    return enrollment


def apply_intent(registration: CourseRegistration, intent: str) -> Enrollment | None:
    """After a "next cohort" registration is saved: start self-paced when asked."""

    if registration.course_id is not None or intent != INTENT_SELF_PACED:
        return None
    return enroll_self_paced(registration)


def self_paced_enrollment(registration: CourseRegistration) -> Enrollment | None:
    user = _account_for(registration)
    if user is None:
        return None
    family = campaign_family(registration.campaign)
    if family is None:
        return None
    return (
        Enrollment.objects.filter(
            student=user, course__course=family, course__delivery_mode=DeliveryMode.SELF_PACED
        )
        .select_related("course", "course__course")
        .first()
    )


def start_self_paced(
    user, campaign: RegistrationCampaign, *, intent: str = INTENT_SELF_PACED, rollover=True
) -> CourseRegistration | None:
    """One-click start for a signed-in member with a complete profile.

    Creates (or reopens) the member's "next cohort" registration on
    ``campaign`` and, for :data:`INTENT_SELF_PACED`, the self-paced
    enrollment.  ``None`` when the campaign promotes a cohort (register for it
    instead) or the account has no address.
    """

    from courses.registration_confirmation import confirm_existing_member_registration
    from courses.services import email_verification
    from courses.services import registration_flow as flow
    from courses.views.registration_form import apply_profile_to_registration

    if not offers_next_cohort_choice(campaign) or not (user.email or "").strip():
        return None
    now = timezone.now()
    with transaction.atomic():
        registration = flow.existing_registration(campaign, user=user, include_stale=True)
        reopened = registration is not None and is_stale_registration(registration, campaign)
        if registration is not None and not reopened:
            confirm_existing_member_registration(registration, user)
            if not registration.rollover and rollover:
                registration.rollover = True
                registration.save(update_fields=["rollover", "updated_at"])
            apply_intent(registration, intent)
            return registration
        if flow._address_already_confirmed(user):
            decision = email_verification.CONFIRMED
        else:
            _address, decision = email_verification.claim(user.email, now)
        confirmed = decision == email_verification.CONFIRMED
        if registration is None:
            registration = CourseRegistration(campaign=campaign, user=user, email=user.email)
            apply_profile_to_registration(registration, user)
            registration.status = _registration_status(campaign, None)
            registration.rollover = bool(rollover)
            flow._before_member_insert(registration, confirmed=confirmed, now=now)
            registration.save()
            generation = ""
        else:
            reopen_registration(registration, rollover=rollover)
            registration.user = user
            if confirmed:
                flow._before_member_insert(registration, confirmed=True, now=now)
            registration.save()
            generation = str(int(now.timestamp()))
        apply_intent(registration, intent)
        flow.after_registration_created(
            registration,
            confirmed=confirmed or registration.email_confirmed,
            token_issued=True,
            awaiting=decision == email_verification.AWAITING,
            generation=generation,
        )
    return registration


def continue_self_paced(user, cohort: Cohort) -> CourseRegistration | None:
    """The finished card's "Continue self-paced and join the next cohort"."""

    from courses.services.registration_campaigns import next_edition_campaign_for_cohort

    campaign = next_edition_campaign_for_cohort(cohort)
    if campaign is None:
        return None
    return start_self_paced(user, campaign, intent=INTENT_SELF_PACED, rollover=True)


# -- emails ------------------------------------------------------------------


def _site_url(path: str) -> str:
    if not path:
        return ""
    if path.startswith("http"):
        return path
    return f"{str(settings.COMMUNITY_BASE['SITE_URL']).rstrip('/')}{path}"


def opt_out_token(registration: CourseRegistration) -> str:
    return registration.confirmation_management_token


def opt_out_url(registration: CourseRegistration) -> str:
    return _site_url(reverse("self_paced_stay", args=[opt_out_token(registration)]))


def registration_for_opt_out(token: str) -> CourseRegistration | None:
    try:
        pk, email = signing.loads(
            token,
            salt=_MANAGEMENT_SALT,
            max_age=int(OPT_OUT_TOKEN_MAX_AGE.total_seconds()),
        )
    except (signing.BadSignature, ValueError, TypeError):
        return None
    return (
        CourseRegistration.objects.select_related("campaign", "course", "user")
        .filter(pk=pk, email_normalized=email)
        .first()
    )


def is_teaching_out(campaign: RegistrationCampaign) -> bool:
    """MediaGen's live cohort still runs after its registration closed.

    ``stop_registration`` promotes no cohort while the current one teaches
    out, so a self-paced start then begins beside a running cohort, not in
    the gap between cohorts.  The welcome's usual wording would say
    otherwise: "No live cohort is running right now", and a move into the
    next one that this course's rollover exclusion never makes.  Only this
    course is corrected (intake 86d65727).
    """

    if campaign.slug not in ROLLOVER_EXCLUDED_CAMPAIGNS or campaign.current_course_id is not None:
        return False
    family = campaign_family(campaign)
    if family is None:
        return False
    today = timezone.localdate()
    return (
        Cohort.objects.filter(
            course=family,
            delivery_mode=DeliveryMode.LIVE,
            finished=False,
            start_date__lte=today,
        )
        .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
        .exists()
    )


def send_self_paced_welcome(registration: CourseRegistration, generation: str = "") -> None:
    """The self-paced variant of "you're registered"."""

    from course_management.mail_payloads import registration_email
    from course_management.package_mail import mail_idempotency_key, send_package_mail
    from course_management.public_urls import slack_join_url

    email = registration_email(registration)
    if not email:
        return
    family = campaign_family(registration.campaign)
    enrollment = self_paced_enrollment(registration)
    cohort = enrollment.course if enrollment is not None else None
    key_parts = [str(registration.pk)]
    if generation:
        key_parts.append(generation)
    send_package_mail(
        purpose=WELCOME_PURPOSE,
        to=email,
        context={
            "course_title": family.title if family is not None else registration.campaign.title,
            "start_url": _site_url(first_module_url(family, cohort)),
            "rollover": bool(registration.rollover),
            "self_paced_only": family_is_self_paced_only(family),
            "teach_out": is_teaching_out(registration.campaign),
            "slack_url": slack_join_url(),
        },
        idempotency_key=mail_idempotency_key(WELCOME_PURPOSE, *key_parts),
        category="email_course_updates",
        user=registration.user,
    )


def send_rollover_mail(registration: CourseRegistration, cohort: Cohort, *, application: bool):
    from community_base.mail.models import EmailDelivery

    from course_management.mail_payloads import registration_email
    from course_management.package_mail import mail_idempotency_key, send_package_mail
    from courses.views.url_utils import canonical_cohort_url_kwargs

    email = registration_email(registration)
    if not email:
        return
    key = mail_idempotency_key(ROLLOVER_PURPOSE, str(registration.pk), str(cohort.pk))
    if EmailDelivery.objects.filter(idempotency_key=key).exists():
        # A rerun: the one email went out.  Its context carries a freshly
        # signed (timestamped) opt-out link, so sending again would not match
        # the stored delivery and the mail package would refuse the key.
        return
    family = cohort.course
    send_package_mail(
        purpose=ROLLOVER_PURPOSE,
        to=email,
        context={
            "course_title": family.title if family is not None else cohort.title,
            "cohort_year": str(cohort.year),
            "start_date": _date(cohort.start_date) if cohort.start_date else "",
            "course_url": _site_url(reverse("cohort", kwargs=canonical_cohort_url_kwargs(cohort))),
            "stay_self_paced_url": opt_out_url(registration),
            "requires_approval": application,
        },
        idempotency_key=key,
        category="email_course_updates",
        user=registration.user,
    )


# -- rollover ----------------------------------------------------------------


def queue_rollover(campaign: RegistrationCampaign, cohort: Cohort, *, using="default") -> None:
    """One durable job per opening, queued by ``RegistrationCampaign.save``.

    The save has just attached the campaign's waiting registrations
    (``registration_attach``): every one with ``rollover`` on gets the cohort,
    and the confirmed ones are stamped ``rolled_over_at``.  The job enrolls
    those and emails them.
    """

    from community_base.jobs import dispatch_after_commit

    if campaign.slug in ROLLOVER_EXCLUDED_CAMPAIGNS:
        return
    dispatch_after_commit(
        ROLLOVER_HANDLER,
        f"self-paced-rollover:{campaign.pk}:{cohort.pk}",
        {"campaign_id": campaign.pk, "cohort_id": cohort.pk},
        max_attempts=ROLLOVER_MAX_ATTEMPTS,
        using=using,
    )


def rollover_candidates(campaign: RegistrationCampaign, cohort: Cohort):
    """The confirmed rows the opening of ``cohort`` rolled over."""

    return CourseRegistration.objects.filter(
        campaign=campaign,
        course=cohort,
        rollover=True,
        email_confirmed=True,
        rolled_over_at__isnull=False,
    )


def run_rollover(campaign_id: int, cohort_id: int) -> int:
    """Enroll and email every confirmed row rolled into ``cohort``; return how many.

    Safe to run again: the enrollment is ``get_or_create`` and the email is
    keyed per registration and cohort, so a second run creates and sends
    nothing.  An application campaign (the campaign's or the cohort's
    approval gate) creates no enrollment: the row waits for review as an
    application, and the email says so.  An unconfirmed row is never rolled
    over.
    """

    from courses.registration_wall import offer_requires_approval

    campaign = RegistrationCampaign.objects.filter(pk=campaign_id).first()
    cohort = Cohort.objects.select_related("course").filter(pk=cohort_id).first()
    if campaign is None or cohort is None or campaign.slug in ROLLOVER_EXCLUDED_CAMPAIGNS:
        return 0
    application = offer_requires_approval(campaign, cohort)
    count = 0
    for registration in rollover_candidates(campaign, cohort).select_related("campaign", "user"):
        with transaction.atomic():
            if application:
                if registration.status != CourseRegistration.Status.PENDING:
                    CourseRegistration.objects.filter(pk=registration.pk).update(
                        status=CourseRegistration.Status.PENDING
                    )
                    # The queryset ``update()`` sends no signal: bump the
                    # rolled-over learner explicitly.
                    from courses.services.learner_state import bump_learner_state

                    bump_learner_state(
                        user_ids=[registration.user_id],
                        emails=[registration.email_normalized],
                    )
            else:
                user = _account_for(registration)
                if user is not None:
                    Enrollment.objects.get_or_create(student=user, course=cohort)
            transaction.on_commit(
                partial(send_rollover_mail, registration, cohort, application=application)
            )
        count += 1
    logger.info(
        "self_paced_rollover_done",
        extra={"campaign_id": campaign_id, "cohort_id": cohort_id, "rolled_over": count},
    )
    return count


# -- opting out and the "next cohort" toggle -----------------------------------


class StaySelfPacedRefused(Exception):
    """The live enrollment already holds submitted work; it is not removed."""


def _live_enrollment_has_work(enrollment: Enrollment) -> bool:
    from courses.models.homework import Submission
    from courses.models.project import ProjectSubmission

    return (
        Submission.objects.filter(enrollment=enrollment).exists()
        or ProjectSubmission.objects.filter(enrollment=enrollment).exists()
    )


def stay_self_paced(registration: CourseRegistration) -> None:
    """Leave the live cohort the rollover put the learner in; stay self-paced.

    Removes the live enrollment (never one that already holds a submission),
    clears the cohort and turns rollover off.  The self-paced enrollment stays
    (and is created when missing), so the course stays in "Your courses".
    """

    with transaction.atomic():
        registration = CourseRegistration.objects.select_related("campaign", "user").get(
            pk=registration.pk
        )
        cohort_id = registration.course_id
        user = _account_for(registration)
        if cohort_id is not None and user is not None:
            enrollment = Enrollment.objects.filter(
                student=user, course_id=cohort_id, course__delivery_mode=DeliveryMode.LIVE
            ).first()
            if enrollment is not None:
                if _live_enrollment_has_work(enrollment):
                    raise StaySelfPacedRefused
                enrollment.delete()
        registration.course = None
        registration.rollover = False
        registration.rolled_over_at = None
        registration.status = _registration_status(registration.campaign, None)
        registration.save(
            update_fields=["course", "rollover", "rolled_over_at", "status", "updated_at"]
        )
        enroll_self_paced(registration)


def set_rollover(registration: CourseRegistration, value: bool) -> None:
    """The My course toggle for a "next cohort" registration."""

    CourseRegistration.objects.filter(pk=registration.pk, course__isnull=True).update(
        rollover=bool(value), updated_at=timezone.now()
    )
    # The queryset ``update()`` sends no signal: bump the learner explicitly.
    from courses.services.learner_state import bump_learner_state

    bump_learner_state(
        user_ids=[registration.user_id],
        emails=[registration.email_normalized],
    )


# -- what pages say --------------------------------------------------------------


def _date(value) -> str:
    return f"{value:%B} {value.day}, {value.year}"


def next_live_cohort(family: Course | None) -> Cohort | None:
    """The family's announced live cohort that has not finished, earliest first."""

    if family is None:
        return None
    today = timezone.localdate()
    return (
        Cohort.objects.filter(
            course=family, delivery_mode=DeliveryMode.LIVE, visible=True, finished=False
        )
        .filter(Q(start_date__isnull=True) | Q(start_date__gt=today))
        .order_by("start_date", "id")
        .first()
    )


def _viewer_rows(user):
    from courses.services.viewer_state import viewer_enrollments, viewer_registrations

    return viewer_enrollments(user), viewer_registrations(user)


#: Which families run a self-paced edition is public and changes only with a
#: cohort write, so every homework and project view reads it from this cache
#: (a submit's query budget has no room for it, intake df83d0ef).
_SELF_PACED_FAMILIES_CACHE: SharedTTLCache[tuple[str, tuple[str, ...]], bool] = SharedTTLCache(
    "courses.self_paced_families",
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset({"courses.cohort"}),
)


def _family_runs_self_paced(family_id) -> bool:
    """Whether the family has any self-paced edition."""

    if family_id is None:
        return False

    def compute() -> bool:
        return Cohort.objects.filter(
            course_id=family_id, delivery_mode=DeliveryMode.SELF_PACED
        ).exists()

    savepoints = getattr(connection, "savepoint_ids", None)
    scope = tuple(savepoints) if savepoints else ()
    return _SELF_PACED_FAMILIES_CACHE.get_or_compute((str(family_id), scope), compute)


def practice_notice(
    user,
    cohort: Cohort,
    *,
    family_runs_self_paced: bool | None = None,
) -> str:
    """The "Practice mode" line a homework or project page shows instead of its form.

    Empty when the reader may submit as usual.  A self-paced edition never
    takes graded work; a live edition does not take it from a learner whose
    place in this family is self-paced (a self-paced enrollment, no
    enrollment or registration for this cohort).
    """

    if not getattr(user, "is_authenticated", False) or getattr(user, "is_staff", False):
        return ""
    family_id = cohort.course_id
    runs_self_paced = (
        _family_runs_self_paced(family_id)
        if family_runs_self_paced is None
        else family_runs_self_paced
    )
    if cohort.delivery_mode != DeliveryMode.SELF_PACED and not runs_self_paced:
        # The common case: a family with no self-paced edition has no
        # self-paced learners, and this costs no per-viewer query.
        return ""
    from courses.services.learner_state import (
        learner_enrollments,
        learner_registrations,
        learner_value_active,
    )

    if learner_value_active():
        enrollments = learner_enrollments(user)
        registrations = learner_registrations(user)
    else:
        enrollments, registrations = _viewer_rows(user)
    if cohort.delivery_mode != DeliveryMode.SELF_PACED:
        if any(e.course_id == cohort.pk for e in enrollments):
            return ""
        if any(r.course_id == cohort.pk for r in registrations):
            return ""
        if not any(
            e.course.course_id == family_id and e.course.delivery_mode == DeliveryMode.SELF_PACED
            for e in enrollments
        ):
            return ""
    live = [
        e.course
        for e in enrollments
        if e.course.course_id == family_id
        and e.course.delivery_mode == DeliveryMode.LIVE
        and not e.course.finished
        and e.course.pk != cohort.pk
    ]
    today = timezone.localdate()
    upcoming = [c for c in live if c.start_date is None or c.start_date > today]
    if upcoming:
        joined = min(upcoming, key=lambda c: (c.start_date or today, c.pk))
        when = f" Submissions open {_date(joined.start_date)}." if joined.start_date else ""
        return f"You're in the {joined.year} cohort.{when}"
    nxt = next_live_cohort(cohort.course) if cohort.course_id else None
    notice = "Practice mode. Graded submissions open when the next cohort starts."
    if nxt is not None and nxt.start_date:
        notice += f" The {nxt.year} cohort starts {_date(nxt.start_date)}."
    return notice


@dataclass(frozen=True)
class SelfPacedCard:
    """What a self-paced row in "Your courses" says beyond the title."""

    modules_done: int
    modules_total: int
    registration_id: int | None
    rollover: bool
    rolled_into: Cohort | None


def module_progress(user, family: Course) -> tuple[int, int]:
    """(modules with every lesson read, modules) of the family's shared curriculum."""

    from courses.models import SharedLessonReadState
    from courses.services.course_rail import curriculum_modules

    curriculum_id = (
        Course.objects.filter(pk=family.pk).values_list("shared_curriculum__id", flat=True).first()
    )
    if curriculum_id is None:
        return 0, 0
    modules = curriculum_modules(curriculum_id)
    read_by_module: dict[int, int] = {}
    for module_id in SharedLessonReadState.objects.filter(
        user=user,
        shared_lesson__module__curriculum_id=curriculum_id,
        shared_lesson__published=True,
        shared_lesson__retired_at__isnull=True,
    ).values_list("shared_lesson__module_id", flat=True):
        read_by_module[module_id] = read_by_module.get(module_id, 0) + 1
    done = sum(
        1 for m in modules if m.lesson_count and read_by_module.get(m.pk, 0) >= m.lesson_count
    )
    return done, len(modules)


def self_paced_card(user, cohort: Cohort) -> SelfPacedCard:
    _enrollments, registrations = _viewer_rows(user)
    family = cohort.course
    done, total = module_progress(user, family) if family is not None else (0, 0)
    registration = None
    for row in registrations:
        if row.campaign is None:
            continue
        if campaign_family(row.campaign) == family:
            registration = row
            break
    rolled_into = None
    if registration is not None and registration.course_id and registration.rolled_over_at:
        rolled_into = registration.course
    return SelfPacedCard(
        modules_done=done,
        modules_total=total,
        registration_id=registration.pk if registration is not None else None,
        rollover=bool(registration is not None and registration.rollover),
        rolled_into=rolled_into,
    )
