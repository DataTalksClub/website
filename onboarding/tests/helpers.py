"""Test helpers other apps' suites use for members on the onboarding engine (#670)."""

from __future__ import annotations

from typing import Any

from allauth.account.models import EmailAddress
from django.utils import timezone

from onboarding.models import EntranceAnswers


def answered_member(user: Any, *, verify: bool = True) -> Any:
    """Give a test member saved entrance answers and, with ``verify``, a verified address.

    That is what keeps a member on a domain's own one-click path (event seat,
    course registration, worksheet, newsletter) instead of the questionnaire.
    """

    EntranceAnswers.objects.update_or_create(
        user=user,
        defaults={
            "who": "A synthetic member",
            "what": "Synthetic work",
            "work": "Synthetic Corp",
            "answered_at": timezone.now(),
        },
    )
    if verify and user.email:
        address = EmailAddress.objects.filter(user=user, email__iexact=user.email).first()
        if address is None:
            # Never primary: a test that adds its own primary row keeps it.
            EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=False)
        elif not address.verified:
            address.verified = True
            address.save(update_fields=["verified"])
    return user
