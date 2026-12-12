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
from django.db.models.expressions import RawSQL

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
    # One round trip: the address row, the account row and the identity row
    # each answer from their own index (``upper(email)`` on the first two,
    # ``normalized_email`` on the third).  The previous shape OR-ed across a
    # LEFT JOIN to the identity table, which planned as a sequential scan of
    # every account and every identity row (39 ms on the prod copy for what
    # three index probes answer in under a millisecond).
    from accounts_ext.models import IdentityState

    user_table = User._meta.db_table
    user_pk = User._meta.pk.column
    user_email = User._meta.get_field("email").column
    address_table = EmailAddress._meta.db_table
    address_user = EmailAddress._meta.get_field("user").column
    address_email = EmailAddress._meta.get_field("email").column
    state_table = IdentityState._meta.db_table
    state_user = IdentityState._meta.get_field("user").column
    state_email = IdentityState._meta.get_field("normalized_email").column
    union = (
        f"SELECT {address_user} FROM {address_table}"
        f" WHERE UPPER({address_email}) = UPPER(%s)"
        f" UNION SELECT {user_pk} FROM {user_table}"
        f" WHERE UPPER({user_email}) = UPPER(%s)"
        f" UNION SELECT {state_user} FROM {state_table}"
        f" WHERE {state_email} = %s"
    )
    return list(User.objects.filter(pk__in=RawSQL(union, (email, email, email))).order_by("pk"))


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
