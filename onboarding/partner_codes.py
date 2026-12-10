"""The adapter between onboarding and the partner-code service (W3, ``partners.services``).

Partner codes are attribution only.  The questionnaire keeps a code only when
``partners.services.resolve`` finds it usable and the signup address passes
its optional company-domain rule (``check_email``); anything else is dropped
silently and the ordinary signup continues.  After an intent completes, the
registered hook records one redemption with the intent's public id as the
idempotency reference, so a repeated confirmation never counts twice.  It
never approves anything and never blocks the signup (``onboarding.partners``
runs hooks in their own savepoint and logs failures).
"""

from __future__ import annotations

from typing import Any

from .partners import PARTNER_CODE_KEY, clean_partner_code


def usable_code(value: object, email: str = "") -> Any:
    """The usable ``PartnerCode`` for a typed or remembered code, else ``None``."""

    from partners import services

    if not clean_partner_code(value):
        return None
    code = services.resolve(value)
    if code is None:
        return None
    if email and not services.check_email(code, email):
        return None
    return code


def remembered_code_value(request: Any) -> str:
    """The code a partner link (``/p/<code>/``) left in this visitor's session."""

    from partners import services

    code = services.remembered_code(request)
    return code.code if code is not None else ""


def redeem_for_intent(user: Any, intent: Any) -> None:
    """The partner hook: one attributed use per completed intent, idempotently."""

    from partners import services

    code = usable_code((intent.context or {}).get(PARTNER_CODE_KEY))
    if code is None:
        return
    services.redeem(code, user, str(intent.public_id), email=intent.email_normalized)
