"""The one action a cohort page offers a reader, chosen by the registration state.

Registration always happens on this site, so the order is fixed: an approved
application when the cohort gates participation, the campaign that promotes this
exact edition, the course's next edition for a closed one, and — only when no
registration is on offer — the course itself.  For a learner already in the
cohort whose materials live off this site, "the course itself" is the homework
open for them right now, so continuing the course stays on the platform and the
repository becomes a secondary link.  The hero button and the
workspace navigation both read this one decision, so the navigation can never
repeat the destination the button already carries.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.urls import reverse

APPROVAL = "approval"
REGISTER = "register"
JOIN = "join"
NEXT_EDITION = "next_edition"
MATERIALS = "materials"
HOMEWORK = "homework"
REPOSITORY = "repository"


@dataclass(frozen=True, slots=True)
class CohortPrimaryAction:
    """Where the cohort hero's one button goes and what it says.

    ``kind`` is the registration state that chose it; ``href`` is empty only
    for ``APPROVAL``, whose panel the template draws from the reader's own
    application status.
    """

    kind: str
    label: str
    href: str = ""
    target: str = ""
    rel: str = ""


def cohort_primary_action(
    *,
    registration_wall_blocked: bool,
    registration_campaign,
    next_edition_campaign,
    has_enrollment: bool,
    has_registration: bool,
    materials_url: str,
    materials_on_platform: bool,
    current_homework_url: str = "",
    cohort_running: bool = False,
    cohort_year: str = "",
    next_edition_label: str = "",
) -> CohortPrimaryAction | None:
    """Return the cohort's single primary action for this reader, or nothing.

    The materials are the action in two different readings.  A learner already
    enrolled or registered opens the course where it is; a visitor whom no
    registration is offered starts it at the first module, the words the course
    family landing uses for the same destination.  A learner whose cohort keeps
    its materials in a repository continues on the homework open for them
    (``current_homework_url``) before being sent off the site.  A cohort with no
    materials at all offers nothing rather than a link off this site.

    A cohort that is running now (``cohort_running``: started, a graded item
    still open) is never "closed": with only the course's campaign to register
    through, the reader joins it (``JOIN``).  A cohort that is over offers the
    family's next step in the family state's own words (``next_edition_label``,
    from ``courses.course_state``).
    """

    if registration_wall_blocked:
        return CohortPrimaryAction(kind=APPROVAL, label="")
    if registration_campaign is not None and not has_enrollment and not has_registration:
        return CohortPrimaryAction(
            kind=REGISTER,
            label="Register for the cohort",
            href=reverse("registration_campaign", args=[registration_campaign.slug]),
        )
    if next_edition_campaign is not None and not has_enrollment and cohort_running:
        return CohortPrimaryAction(
            kind=JOIN,
            label=f"Join the {cohort_year} cohort" if cohort_year else "Join the cohort",
            href=reverse("registration_campaign", args=[next_edition_campaign.slug]),
        )
    if next_edition_campaign is not None and not has_enrollment:
        return CohortPrimaryAction(
            kind=NEXT_EDITION,
            label=next_edition_label or "Register for the next edition",
            href=reverse("registration_campaign", args=[next_edition_campaign.slug]),
        )
    if materials_on_platform:
        learner = has_enrollment or has_registration
        return CohortPrimaryAction(
            kind=MATERIALS,
            label="Course materials" if learner else "Start module 1",
            href=materials_url,
        )
    if current_homework_url and (has_enrollment or has_registration):
        return CohortPrimaryAction(
            kind=HOMEWORK,
            label="Open current homework",
            href=current_homework_url,
        )
    if materials_url:
        return CohortPrimaryAction(
            kind=REPOSITORY,
            label="Open the course on GitHub",
            href=materials_url,
            target="_blank",
            rel="noopener noreferrer",
        )
    return None
