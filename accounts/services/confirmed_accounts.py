"""The account an address-proving click resolves to.

A flow that collects an address from a signed-out visitor (the community
survey's "continue with email") sends one email with a confirmation link.
The click proves the visitor owns the address, so:

* an address with no account gets a new passwordless account whose address
  row is verified (members sign in with Google, GitHub, Slack or by setting a
  password through "forgot password"; the verified row is what lets a
  provider's verified address find this account, see
  ``accounts.auth.ConsolidatingSocialAccountAdapter``);
* an address that already has exactly one account resolves to it, and that
  account's row for the address is marked verified;
* an address held by more than one account resolves to none: the caller
  leaves its record unlinked rather than guess.

The same rules the event "create my account" step uses
(``content.public_views._create_verified_account``).
"""

from __future__ import annotations

import re
import secrets
from typing import Any

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q

from accounts.identity_values import normalize_account_email


def unique_username(email: str) -> str:
    """``username`` is still a unique column; allauth does not fill it here."""

    base = re.sub(r"[^a-z0-9._-]", "", email.split("@", 1)[0].lower())[:120] or "member"
    candidate = base
    while get_user_model().objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}-{secrets.token_hex(3)}"
    return candidate


def _matching_accounts(email: str) -> list:
    User = get_user_model()
    row_users = EmailAddress.objects.filter(email__iexact=email).values_list("user_id", flat=True)
    return list(
        User.objects.filter(
            Q(pk__in=row_users) | Q(email__iexact=email) | Q(identity__normalized_email=email)
        )
        .distinct()
        .order_by("pk")
    )


@transaction.atomic(savepoint=False)
def account_for_confirmed_email(email: str, *, first_name: str = "") -> tuple[Any | None, bool]:
    """``(user, created)`` for an address its owner just confirmed by a click."""

    normalized = normalize_account_email(email)
    if normalized is None:
        return None, False
    matches = _matching_accounts(normalized)
    if len(matches) > 1:
        return None, False
    if matches:
        user = matches[0]
        address = EmailAddress.objects.filter(user=user, email__iexact=normalized).first()
        if address is None:
            has_primary = EmailAddress.objects.filter(user=user, primary=True).exists()
            EmailAddress.objects.create(
                user=user, email=normalized, verified=True, primary=not has_primary
            )
        elif not address.verified:
            address.verified = True
            address.save(update_fields=["verified"])
        return user, False
    user = get_user_model()(
        email=normalized,
        username=unique_username(normalized),
        first_name=first_name.strip()[:150],
    )
    user.set_unusable_password()
    user.save()
    EmailAddress.objects.create(user=user, email=normalized, verified=True, primary=True)
    return user, True
