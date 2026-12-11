"""Test helpers other apps' suites use for members on the onboarding engine (#670)."""

from __future__ import annotations

from typing import Any

from allauth.account.models import EmailAddress

from courses.models.learner_profile import ensure_learner_profile


def answered_member(user: Any, *, verify: bool = True) -> Any:
    """Give a test member a saved bio and, with ``verify``, a verified address.

    That is what keeps a member on a domain's own one-click path (event seat,
    course registration, worksheet, newsletter) instead of the questionnaire:
    the profile step is done, so no questions are asked again.
    """

    profile = ensure_learner_profile(user)
    if not (profile.about_me or "").strip():
        profile.about_me = "A synthetic member"
        profile.save(update_fields=["about_me"])
    if verify and user.email:
        address = EmailAddress.objects.filter(user=user, email__iexact=user.email).first()
        if address is None:
            # Never primary: a test that adds its own primary row keeps it.
            EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=False)
        elif not address.verified:
            address.verified = True
            address.save(update_fields=["verified"])
    return user
