"""The partner-code seam (W3 plugs its redemption service in here).

A partner link can prefill a code (``?code=``).  The engine keeps a
well-formed code in the intent's ``context["partner_code"]`` and, after the
action completes, hands the user and the intent to every registered hook.
Codes are attribution only: a hook never approves anything, and a hook that
fails or rejects the code never blocks the ordinary signup.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from django.db import transaction

logger = logging.getLogger(__name__)

PARTNER_CODE_KEY = "partner_code"
_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

PartnerHook = Callable[[Any, Any], None]
_HOOKS: list[PartnerHook] = []


def clean_partner_code(value: object) -> str:
    """The code when it is well formed, else "" (an odd code is simply dropped)."""

    if not isinstance(value, str):
        return ""
    code = value.strip()
    return code if _CODE.fullmatch(code) else ""


def register_partner_hook(hook: PartnerHook) -> None:
    if hook not in _HOOKS:
        _HOOKS.append(hook)


def unregister_partner_hook(hook: PartnerHook) -> None:
    if hook in _HOOKS:
        _HOOKS.remove(hook)


def run_partner_hooks(user: Any, intent: Any) -> None:
    if not clean_partner_code((intent.context or {}).get(PARTNER_CODE_KEY)):
        return
    for hook in tuple(_HOOKS):
        try:
            # A savepoint per hook: a failing hook never poisons the signup.
            with transaction.atomic():
                hook(user, intent)
        except Exception:
            logger.exception("onboarding_partner_hook_failed", extra={"intent_id": intent.pk})
