"""Approval gates cohort participation; public course materials remain readable.

The flag belongs to the delivery, so repointing or closing a registration
campaign cannot unlock an earlier cohort. This mirrors CMP's registration wall.
"""

from django.core.exceptions import PermissionDenied

from course_management.mail_payloads import normalized_user_email
from courses.models.cohort import CourseRegistration
from courses.services.viewer_state import viewer_registrations


def _viewer_registrations_for(user):
    """The reader's registrations: the shared learner value inside a request, live outside it."""

    from courses.services.learner_state import learner_value_active

    if not learner_value_active():
        return viewer_registrations(user)
    from courses.services.learner_state import learner_registrations

    return learner_registrations(user)


def registration_wall_status_for_user(cohort, user):
    if not user.is_authenticated:
        return None
    email = normalized_user_email(user)
    if not email:
        return None
    for registration in _viewer_registrations_for(user):
        if registration.course_id == cohort.pk and registration.email_normalized == email:
            return registration.status
    return None


def registration_wall_blocks_user(cohort, user):
    if not cohort.requires_registration_approval or user.is_staff:
        return False
    if not user.is_authenticated:
        return True
    email = normalized_user_email(user)
    if not email:
        return True
    return not any(
        registration.course_id == cohort.pk
        and registration.email_normalized == email
        and registration.status == CourseRegistration.Status.APPROVED
        for registration in _viewer_registrations_for(user)
    )


def require_registration_approval(cohort, user):
    if registration_wall_blocks_user(cohort, user):
        raise PermissionDenied("Registration approval is required before submitting.")


def offer_requires_approval(campaign, cohort) -> bool:
    """Whether a registration for this offer is an application.

    Either record can gate it: the campaign (``requires_approval``) or the
    cohort (``requires_registration_approval``).  Only then does a row's
    ``status`` mean anything to the learner -- an open campaign approves on
    submit, and imported historical rows keep the column's pending default.
    """

    return bool(
        (campaign is not None and getattr(campaign, "requires_approval", False))
        or (cohort is not None and cohort.requires_registration_approval)
    )


def application_status(registration, *, campaign=None, cohort=None) -> str | None:
    """The learner-facing application status of ``registration``, or ``None``.

    ``None`` for a missing row and for a row on an offer that does not ask
    for approval (that is a plain registration).  Display only: participation
    stays decided by :func:`registration_wall_blocks_user`.
    """

    if registration is None:
        return None
    campaign = campaign if campaign is not None else registration.campaign
    cohort = cohort if cohort is not None else registration.course
    if not offer_requires_approval(campaign, cohort):
        return None
    return registration.status


def applications_closed_for(cohort) -> bool:
    """The cohort's registration campaign has stopped taking applications.

    The wall stays (coursework still needs approval); only its call to action
    changes from "apply" to the next-cohort waitlist.  The campaign is the one
    the cohort's registration URL names, as for any closed edition.
    """

    from courses.genmedia_policy import CAMPAIGN_SLUG
    from courses.models.cohort import RegistrationCampaign
    from courses.services.registration_campaigns import campaign_slug_in_registration_url
    from courses.services.registration_flow import notify_only_sign_up

    if cohort is None or not cohort.requires_registration_approval:
        return False
    family_slug = getattr(getattr(cohort, "course", None), "slug", "")
    if CAMPAIGN_SLUG not in (
        family_slug,
        campaign_slug_in_registration_url(cohort.registration_url),
        cohort.slug.rsplit("-", 1)[0],
    ):
        return False
    campaign = RegistrationCampaign.objects.filter(slug=CAMPAIGN_SLUG, is_active=True).first()
    return campaign is not None and notify_only_sign_up(campaign)


def registration_wall_context(cohort, user):
    closed = bool(
        cohort
        and cohort.requires_registration_approval
        and not user.is_staff
        and applications_closed_for(cohort)
    )
    context = {
        "registration_applications_closed": closed,
        "registration_wall": bool(cohort and cohort.requires_registration_approval),
        "registration_wall_blocked": bool(cohort and registration_wall_blocks_user(cohort, user)),
        "registration_wall_status": registration_wall_status_for_user(cohort, user)
        if cohort
        else None,
    }
    if closed:
        # The closed block's one action: the next-cohort waitlist campaign.
        from courses.genmedia_policy import CAMPAIGN_SLUG
        from courses.models.cohort import RegistrationCampaign

        context["registration_campaign"] = RegistrationCampaign.objects.filter(
            slug=CAMPAIGN_SLUG, is_active=True
        ).first()
    return context
