"""The one action a course family landing offers a reader.

A family landing's goal is registration (``_docs/design/page-goals.md``), so the
cohort that is *coming* drives the button, never a cohort that is over:

1. A reader already registered for the cohort on offer sees that state and a
   secondary way into the materials instead of a second registration button.
   Behind an approval gate (the campaign's or the cohort's) that state is the
   application's own -- under review, not accepted, accepted but not enrolled
   yet -- or the enrollment, never a bare "registered".
2. A reader enrolled in a cohort that is running now continues in it.
3. An open registration -- the upcoming cohort's own, or the family's campaign
   when that cohort is unpublished -- registers for it.  The button names the
   year only when a published cohort backs it.
4. Without any registration: the cohort to join, the self-paced edition, the
   first module, or the repository.

A finished enrollment never decides anything here: the reader's past cohorts are
listed in the page's own "Cohort editions" chapter.  The hero and the closing
panel both draw this one decision, so they can never disagree.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from django.urls import reverse

from courses.course_state import (
    BETWEEN,
    LIVE_RUNNING,
    SELF_PACED_ONLY,
    UPCOMING_ANNOUNCED,
    FamilyCourseState,
)
from courses.models.cohort import Cohort, DeliveryMode
from courses.services.self_paced import INTENT_NOTIFY, INTENT_SELF_PACED

REGISTERED = "registered"
APPLICATION = "application"
CONTINUE = "continue"
APPROVAL = "approval"
REGISTER = "register"
ENROLL = "enroll"
SELF_PACED = "self_paced"
MATERIALS = "materials"
REPOSITORY = "repository"

# The kinds that ask a reader to sign up for a cohort; the landing pairs them
# with a secondary start-now route.  An approval gate is not among them: the
# materials open after registration, so a reader who has not applied sees only
# "Apply for this course" (owner, 2026-12-11).
SIGN_UP_KINDS = frozenset({REGISTER, ENROLL})

_NEW_TAB = {"target": "_blank", "rel": "noopener noreferrer"}


@dataclass(frozen=True, slots=True)
class FamilyPrimaryAction:
    """What the family hero's primary slot shows.

    ``label``/``href`` are the button; ``status`` is a sentence drawn instead of a
    button (the registered state, or an application's state) and is paired with
    ``pill`` (an existing ``.status-pill`` label) in ``pill_variant``.
    ``APPROVAL`` carries neither: its panel reads the reader's own application status.
    """

    kind: str
    label: str = ""
    href: str = ""
    target: str = ""
    rel: str = ""
    status: str = ""
    pill: str = ""
    pill_variant: str = ""
    cohort: Cohort | None = None
    #: The family state's second action (``courses.course_state``): "Browse the
    #: program" or "Start self-paced now".
    secondary_label: str = ""
    secondary_href: str = ""
    secondary_target: str = ""
    secondary_rel: str = ""
    #: Drawn from the family's course state; the template then draws only the
    #: state's own secondary action, never the generic start-now one.
    state_driven: bool = False

    @property
    def asks_to_sign_up(self) -> bool:
        return self.kind in SIGN_UP_KINDS


def cohort_is_upcoming(cohort: Cohort, today: date) -> bool:
    """A live cohort with a start date still ahead of ``today``."""

    return (
        cohort.delivery_mode == DeliveryMode.LIVE.value
        and not cohort.finished
        and cohort.start_date is not None
        and cohort.start_date > today
    )


def cohort_is_running(cohort: Cohort, today: date) -> bool:
    """A cohort a learner can work in right now.

    Live: started, not marked finished and not past its end date.  Self-paced:
    any edition not marked finished, since it has no calendar of its own.
    """

    if cohort.finished:
        return False
    if cohort.delivery_mode == DeliveryMode.SELF_PACED.value:
        return True
    if cohort.start_date is None or cohort.start_date > today:
        return False
    return cohort.end_date is None or cohort.end_date >= today


def upcoming_cohort(cohorts, today: date) -> Cohort | None:
    """The earliest published cohort that has not started yet."""

    return min(
        (cohort for cohort in cohorts if cohort_is_upcoming(cohort, today)),
        key=lambda cohort: (cohort.start_date, cohort.id),
        default=None,
    )


def cohort_words(cohort: Cohort | None) -> str:
    return f"the {cohort.identifier} cohort" if cohort is not None else "the next cohort"


def family_primary_action(
    *,
    family_slug: str,
    registration_campaign,
    offered_cohort: Cohort | None,
    registered_for_offer: bool,
    running_cohort: Cohort | None,
    application_status: str | None = None,
    enrolled_in_offer: bool = False,
    registration_wall_blocked: bool,
    enroll_cohort: Cohort | None,
    self_paced_cohort: Cohort | None,
    materials_url: str,
    materials_on_platform: bool,
    course_state: FamilyCourseState | None = None,
) -> FamilyPrimaryAction | None:
    """Return the family's single primary action for this reader, or nothing.

    ``offered_cohort`` is the published cohort a registration is for: the one the
    campaign promotes, or the upcoming cohort the family campaign collects
    registrations for.  ``None`` with a campaign means the cohort is not
    published (or not announced): the campaign still registers, as "the next
    cohort".  ``registered_for_offer`` is true when the reader already holds a
    registration or an enrollment for that offer.  ``application_status`` is that
    registration's status when the offer asks for approval (``None`` otherwise),
    and ``enrolled_in_offer`` whether the reader holds an enrollment in the
    offered cohort: the two are separate records and are never equated.

    ``course_state`` (``courses.course_state``) is the family's state today.
    With it, a reader with nothing to continue gets that state's action and
    its one secondary action; without it (an application course keeps its
    curated hero) the original chain below decides.
    """

    continue_action = (
        FamilyPrimaryAction(
            kind=CONTINUE,
            label=f"Continue in the {running_cohort.identifier} cohort",
            href=reverse("cohort", args=[family_slug, running_cohort.identifier]),
            cohort=running_cohort,
        )
        if running_cohort is not None
        else None
    )
    # Enrolled in the very cohort a campaign is still promoting: the learner is
    # in it already, so the course continues rather than "registered".
    if continue_action is not None and offered_cohort is not None:
        if running_cohort is not None and offered_cohort.pk == running_cohort.pk:
            return continue_action
    # Behind an approval gate a registration is an application: until it is
    # approved the reader sees its status (or the way to apply), never
    # "registered".
    if application_status == "pending":
        return FamilyPrimaryAction(
            kind=APPLICATION,
            status=f"Your application for {cohort_words(offered_cohort)} is under review",
            pill="Under review",
            pill_variant="status-pill-wait",
            cohort=offered_cohort,
        )
    if application_status == "rejected":
        return FamilyPrimaryAction(
            kind=APPLICATION,
            status=f"Your application for {cohort_words(offered_cohort)} was not accepted",
            pill="Not accepted",
            cohort=offered_cohort,
        )
    if registration_wall_blocked:
        return FamilyPrimaryAction(kind=APPROVAL, cohort=offered_cohort)
    if application_status == "approved" and enrolled_in_offer:
        return FamilyPrimaryAction(
            kind=REGISTERED,
            status=f"You're enrolled in {cohort_words(offered_cohort)}",
            pill="Enrolled",
            pill_variant="status-pill-mint",
            cohort=offered_cohort,
        )
    if application_status == "approved":
        return FamilyPrimaryAction(
            kind=REGISTERED,
            status=f"Application accepted for {cohort_words(offered_cohort)}. Not enrolled yet.",
            pill="Accepted",
            pill_variant="status-pill-mint",
            cohort=offered_cohort,
        )
    if registered_for_offer:
        # Between cohorts, or in a self-paced course, the registration is the
        # self-paced path: the next step is module 1, not a cohort's start.
        between_cohorts = course_state is not None and not course_state.has_dates
        return FamilyPrimaryAction(
            kind=REGISTERED,
            status=(
                "You're registered. Start the course whenever you like."
                if between_cohorts
                else f"You're registered for {cohort_words(offered_cohort)}"
            ),
            pill="Registered",
            pill_variant="status-pill-mint",
            cohort=offered_cohort,
        )
    if continue_action is not None:
        return continue_action
    if course_state is not None:
        state_action = _state_action(
            course_state,
            family_slug=family_slug,
            registration_campaign=registration_campaign,
            enroll_cohort=enroll_cohort,
            self_paced_cohort=self_paced_cohort,
            materials_url=materials_url,
            materials_on_platform=materials_on_platform,
        )
        if state_action is not None:
            return state_action
    if registration_campaign is not None:
        return FamilyPrimaryAction(
            kind=REGISTER,
            label=f"Register for {cohort_words(offered_cohort)}",
            href=reverse("registration_campaign", args=[registration_campaign.slug]),
            cohort=offered_cohort,
        )
    if enroll_cohort is not None:
        return FamilyPrimaryAction(
            kind=ENROLL,
            label=(
                f"Register for the {enroll_cohort.identifier} cohort"
                if not enroll_cohort.finished
                else "Register for the course"
            ),
            href=reverse("cohort_enrollment", args=[family_slug, enroll_cohort.identifier]),
            cohort=enroll_cohort,
        )
    if self_paced_cohort is not None:
        return FamilyPrimaryAction(
            kind=SELF_PACED,
            label="Start the self-paced course",
            href=reverse("cohort", args=[family_slug, self_paced_cohort.identifier]),
            cohort=self_paced_cohort,
        )
    if materials_on_platform and materials_url:
        return FamilyPrimaryAction(kind=MATERIALS, label="Start module 1", href=materials_url)
    if materials_url:
        return FamilyPrimaryAction(
            kind=REPOSITORY,
            label="Open the course on GitHub",
            href=materials_url,
            target=_NEW_TAB["target"],
            rel=_NEW_TAB["rel"],
        )
    return None


#: The family page's program section, the target of "Browse the program".
PROGRAM_ANCHOR = "#course-program"


def _start_self_paced(
    *,
    family_slug: str,
    self_paced_cohort: Cohort | None,
    materials_url: str,
    materials_on_platform: bool,
) -> tuple[str, dict[str, str]]:
    """Where "start self-paced" goes without a registration: the self-paced edition or module 1."""

    if self_paced_cohort is not None:
        return reverse("cohort", args=[family_slug, self_paced_cohort.identifier]), {}
    if materials_url:
        return materials_url, ({} if materials_on_platform else dict(_NEW_TAB))
    return "", {}


def intent_href(campaign_href: str, intent: str) -> str:
    """The campaign link that opens its form with ``intent`` preselected.

    On the page that hosts the form the link becomes ``#register-<intent>``
    (``courses.views.course``); elsewhere the campaign URL's 301 keeps the
    query and the panel presets the hidden field from it.
    """

    return f"{campaign_href}?intent={intent}" if campaign_href else ""


def _state_action(
    course_state: FamilyCourseState,
    *,
    family_slug: str,
    registration_campaign,
    enroll_cohort: Cohort | None,
    self_paced_cohort: Cohort | None,
    materials_url: str,
    materials_on_platform: bool,
) -> FamilyPrimaryAction | None:
    """The state's primary and secondary action for a reader with nothing to continue.

    Every sign-up reuses the one registration flow: the family campaign's
    section on this page.  "Start self-paced" registers through it too (a
    registration with no cohort, the self-paced path that exists today) and
    the registered reader is then offered "Start module 1".  Between cohorts
    the hero has that one action: "Notify me about the next cohort" is said
    once on the page, on the live-cohort card (owner 2026-12-10).
    """

    campaign_href = (
        reverse("registration_campaign", args=[registration_campaign.slug])
        if registration_campaign is not None
        else ""
    )
    self_paced_href, self_paced_attrs = _start_self_paced(
        family_slug=family_slug,
        self_paced_cohort=self_paced_cohort,
        materials_url=materials_url,
        materials_on_platform=materials_on_platform,
    )
    cohort = course_state.cohort
    state = course_state.state
    secondary_label = course_state.secondary_label
    secondary_href = ""
    secondary_attrs: dict[str, str] = {}
    href = campaign_href
    attrs: dict[str, str] = {}
    kind = REGISTER
    if state in (LIVE_RUNNING, UPCOMING_ANNOUNCED):
        if not href and cohort is not None:
            if enroll_cohort is not None and enroll_cohort.pk == cohort.pk:
                href, kind = (
                    reverse("cohort_enrollment", args=[family_slug, cohort.identifier]),
                    ENROLL,
                )
            else:
                href, kind = reverse("cohort", args=[family_slug, cohort.identifier]), ENROLL
        if state == LIVE_RUNNING:
            secondary_href = PROGRAM_ANCHOR
            if course_state.registration_closed and campaign_href:
                href = intent_href(campaign_href, INTENT_NOTIFY)
        elif secondary_label:
            secondary_href, secondary_attrs = self_paced_href, self_paced_attrs
    elif state in (BETWEEN, SELF_PACED_ONLY):
        if href:
            # The one registration form tells the two apart by its intent
            # (courses.services.self_paced): "Start self-paced" also enrolls
            # in the self-paced edition, "Notify me" only registers.
            href = intent_href(campaign_href, INTENT_SELF_PACED)
        else:
            href, attrs, kind = self_paced_href, self_paced_attrs, SELF_PACED
    if not href:
        return None
    if not secondary_href:
        secondary_label = ""
    return FamilyPrimaryAction(
        kind=kind,
        label=course_state.primary_label,
        href=href,
        target=attrs.get("target", ""),
        rel=attrs.get("rel", ""),
        cohort=cohort,
        secondary_label=secondary_label,
        secondary_href=secondary_href,
        secondary_target=secondary_attrs.get("target", ""),
        secondary_rel=secondary_attrs.get("rel", ""),
        state_driven=True,
    )
