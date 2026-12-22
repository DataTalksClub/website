"""Partner codes: attribution and routing only.

A partner code tags a signup with the partner campaign that brought it and
routes the partner's link to a campaign page. It never approves, grants or
skips anything: Slack access, course seats, event seats and email
verification keep their ordinary rules. A code that is unknown, expired,
disabled or exhausted behaves exactly like no code -- callers continue the
ordinary signup.

Stable service API (called by the onboarding engine; keep these signatures):

``resolve(code_str) -> PartnerCode | None``
    Look up a usable code, case-insensitively. ``None`` for unknown, expired,
    disabled or exhausted codes and for malformed input. Never raises for
    ordinary invalid input.

``check_email(code, email) -> bool``
    Whether ``email`` satisfies the code's optional company-domain rule
    (the domain itself or any subdomain). ``True`` when the code has no rule.

``redeem(code, user, intent_ref, *, email=None) -> PartnerRedemption | None``
    Record one attributed use. ``user`` may be ``None`` until the onboarding
    flow has a verified account; ``intent_ref`` is an opaque caller reference
    (max 128 characters) that identifies the pending intent. Idempotent: the
    same user, or the same intent reference, never counts twice -- a repeat
    returns the existing row, and redeeming again with the user for an
    earlier anonymous intent binds that user to it. The redemption limit is
    enforced atomically with a conditional update. Only the email *domain* is
    stored. Returns ``None`` (never raises) for a missing, unusable or
    domain-mismatched code, or when neither a user nor an intent reference is
    given.

``remember(request, code)`` / ``remembered_code(request) -> PartnerCode | None``
    Keep the code from a partner link in the visitor's (signed, server-side)
    session, and read it back re-resolved, so a code that stopped being usable
    is dropped.

The Studio commands (``create_code``, ``update_code``, ``set_disabled``) are
the only writers of code configuration; each one is audited.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.urls import Resolver404
from django.urls import resolve as resolve_route
from django.utils import timezone
from django.utils.text import slugify

from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent

from .models import PartnerCode, PartnerRedemption

SESSION_KEY = "partners.code"
QUERY_PARAMETER = "partner"
CODE_MIN_LENGTH = 3
CODE_MAX_LENGTH = 32
INTENT_REF_MAX_LENGTH = 128
_CODE = re.compile(r"^[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_AUDIT_TARGET = "partners.code"


class PartnerCodeError(ValueError):
    """Field-scoped validation failure for a Studio command."""

    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = errors
        super().__init__("; ".join(f"{field}: {message}" for field, message in errors.items()))


# --- normalization -------------------------------------------------------


def normalize_code(value: object) -> str:
    """The canonical stored form of a code, or ``""`` when it cannot be one."""

    if not isinstance(value, str):
        return ""
    code = value.strip().upper()
    if not CODE_MIN_LENGTH <= len(code) <= CODE_MAX_LENGTH or not _CODE.fullmatch(code):
        return ""
    return code


def normalize_domain(value: object) -> str:
    """A lower-case ASCII host name, or ``""`` when ``value`` is not one."""

    if not isinstance(value, str):
        return ""
    domain = value.strip().lower().lstrip("@").rstrip(".")
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    return domain if _DOMAIN.fullmatch(domain) else ""


def email_domain(email: object) -> str:
    if not isinstance(email, str) or email.count("@") != 1:
        return ""
    local, _, domain = email.strip().rpartition("@")
    return normalize_domain(domain) if local else ""


def derive_code(partner_name: str) -> str:
    """A free code derived from the partner name (``Acme Corp`` -> ``ACME-CORP``)."""

    base = slugify(partner_name).upper()[: CODE_MAX_LENGTH - 3].strip("-")
    base = re.sub(r"[^A-Z0-9-]", "", base).strip("-")
    if len(base) < CODE_MIN_LENGTH:
        base = (base + "-PARTNER").strip("-")[: CODE_MAX_LENGTH - 3]
    candidate, suffix = base, 2
    while PartnerCode.objects.filter(code=candidate).exists():
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def clean_destination(value: object) -> str:
    """A local site path (optionally with a query) that resolves to a page."""

    if not isinstance(value, str):
        raise PartnerCodeError({"destination": "Enter a site path such as /courses/."})
    path = value.strip()
    parts = urlsplit(path)
    if (
        not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or any(ord(char) < 33 or ord(char) == 127 for char in path)
        or parts.scheme
        or parts.netloc
        or len(path) > 500
    ):
        raise PartnerCodeError(
            {"destination": "Enter a path on this site that starts with a single /."}
        )
    if parts.path.startswith("/p/"):
        raise PartnerCodeError({"destination": "A partner link cannot point to another one."})
    try:
        resolve_route(parts.path)
    except Resolver404:
        raise PartnerCodeError({"destination": "No page on this site has that path."}) from None
    return urlunsplit(("", "", parts.path, parts.query, parts.fragment))


# --- public API ----------------------------------------------------------


def _usable(code: PartnerCode, now: Any = None) -> bool:
    now = now or timezone.now()
    if code.is_disabled or code.expires_at <= now:
        return False
    return code.max_redemptions is None or code.redemption_count < code.max_redemptions


def resolve(code_str: object) -> PartnerCode | None:
    normalized = normalize_code(code_str)
    if not normalized:
        return None
    code = PartnerCode.objects.filter(code=normalized).first()
    if code is None or not _usable(code):
        return None
    return code


def check_email(code: PartnerCode, email: object) -> bool:
    rule = code.email_domain
    if not rule:
        return True
    domain = email_domain(email)
    return bool(domain) and (domain == rule or domain.endswith("." + rule))


def _user(user: Any) -> Any:
    if user is None or not getattr(user, "is_authenticated", False) or user.pk is None:
        return None
    return user


def redeem(
    code: PartnerCode | None,
    user: Any,
    intent_ref: str,
    *,
    email: str | None = None,
) -> PartnerRedemption | None:
    if not isinstance(code, PartnerCode) or code.pk is None:
        return None
    account = _user(user)
    ref = intent_ref.strip() if isinstance(intent_ref, str) else ""
    if len(ref) > INTENT_REF_MAX_LENGTH or (account is None and not ref):
        return None
    address = email if email is not None else getattr(account, "email", "")
    if not check_email(code, address):
        return None

    existing = _existing(code, account, ref)
    if existing is not None or (account is not None and ref and _intent_taken(code, ref)):
        return existing

    now = timezone.now()
    try:
        with transaction.atomic():
            claimed = (
                PartnerCode.objects.filter(pk=code.pk, is_disabled=False, expires_at__gt=now)
                .filter(
                    Q(max_redemptions__isnull=True) | Q(redemption_count__lt=F("max_redemptions"))
                )
                .update(redemption_count=F("redemption_count") + 1)
            )
            if not claimed:
                return None
            return PartnerRedemption.objects.create(
                code=code,
                user=account,
                email_domain=email_domain(address),
                intent_ref=ref,
            )
    except IntegrityError:
        # A concurrent duplicate won; its row is the redemption and this
        # transaction's count increment rolled back with the failed insert.
        return _existing(code, account, ref)


def _intent_taken(code: PartnerCode, ref: str) -> bool:
    return PartnerRedemption.objects.filter(code=code, intent_ref=ref).exists()


def _existing(code: PartnerCode, account: Any, ref: str) -> PartnerRedemption | None:
    """The row a repeat call must return, binding a verified user to its intent."""

    if account is not None:
        mine = PartnerRedemption.objects.filter(code=code, user=account).first()
        if mine is not None:
            if ref and mine.intent_ref != ref:
                _retire_duplicate_intent(code, ref)
            return mine
    if not ref:
        return None
    pending = PartnerRedemption.objects.filter(code=code, intent_ref=ref).first()
    if pending is None:
        return None
    if account is None:
        return pending
    if pending.user_id is None:
        updated = PartnerRedemption.objects.filter(pk=pending.pk, user__isnull=True).update(
            user=account
        )
        if updated:
            pending.user = account
            return pending
        pending.refresh_from_db()
    return pending if pending.user_id == account.pk else None


def _retire_duplicate_intent(code: PartnerCode, ref: str) -> None:
    """Drop an anonymous intent row the same verified user already counted once."""

    with transaction.atomic():
        deleted, _ = PartnerRedemption.objects.filter(
            code=code, intent_ref=ref, user__isnull=True
        ).delete()
        if deleted:
            PartnerCode.objects.filter(pk=code.pk, redemption_count__gte=deleted).update(
                redemption_count=F("redemption_count") - deleted
            )


#: Destinations that mean "join the Slack": the request page and the landing.
SLACK_JOIN_PATHS = frozenset({"/community/slack", "/community/slack/", "/slack"})


def destination_url(code: PartnerCode) -> str:
    """The campaign destination with ``?partner=<CODE>`` merged into its query."""

    parts = urlsplit(code.destination)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != QUERY_PARAMETER
    ]
    query.append((QUERY_PARAMETER, code.code))
    path, fragment = parts.path, parts.fragment
    if path in SLACK_JOIN_PATHS:
        # A Slack campaign opens the Join Slack section of the /slack page,
        # which carries the code through sign-in (intake 2955fb98).
        query = [("join", "1"), *((key, value) for key, value in query if key != "join")]
        path, fragment = "/slack", "join"
    return urlunsplit(("", "", path, urlencode(query), fragment))


def remember(request: Any, code: PartnerCode) -> None:
    request.session[SESSION_KEY] = code.code


def forget(request: Any) -> None:
    session = getattr(request, "session", None)
    if session is not None and SESSION_KEY in session:
        del session[SESSION_KEY]


def remembered_code(request: Any) -> PartnerCode | None:
    session = getattr(request, "session", None)
    if session is None:
        return None
    code = resolve(session.get(SESSION_KEY))
    if code is None:
        forget(request)
    return code


# --- Studio commands -----------------------------------------------------


def _clean_fields(data: dict[str, Any], *, instance: PartnerCode | None = None) -> dict[str, Any]:
    errors: dict[str, str] = {}
    cleaned: dict[str, Any] = {}

    name = data.get("partner_name")
    name = name.strip() if isinstance(name, str) else ""
    if not name or len(name) > 200:
        errors["partner_name"] = "Enter the partner or company name (up to 200 characters)."
    cleaned["partner_name"] = name

    try:
        cleaned["destination"] = clean_destination(data.get("destination"))
    except PartnerCodeError as error:
        errors.update(error.errors)

    expires_at = data.get("expires_at")
    if expires_at is None or not hasattr(expires_at, "tzinfo"):
        errors["expires_at"] = "Enter when the code expires."
    elif instance is None and expires_at <= timezone.now():
        errors["expires_at"] = "The expiry must be in the future."
    cleaned["expires_at"] = expires_at

    limit = data.get("max_redemptions")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        errors["max_redemptions"] = "Enter a whole number of at least 1, or leave it empty."
    elif limit is not None and instance is not None and limit < instance.redemption_count:
        errors["max_redemptions"] = (
            f"The limit cannot be below the {instance.redemption_count} redemptions "
            "already recorded."
        )
    cleaned["max_redemptions"] = limit

    raw_domain = data.get("email_domain") or ""
    domain = normalize_domain(raw_domain) if raw_domain else ""
    if raw_domain and not domain:
        errors["email_domain"] = "Enter a domain such as example.com, or leave it empty."
    cleaned["email_domain"] = domain

    if instance is None:
        raw_code = data.get("code") or ""
        code = normalize_code(raw_code) if raw_code else ""
        if raw_code and not code:
            errors["code"] = (
                f"Use {CODE_MIN_LENGTH}-{CODE_MAX_LENGTH} letters, digits or inner hyphens."
            )
        elif code and PartnerCode.objects.filter(code=code).exists():
            errors["code"] = "That code is already in use."
        cleaned["code"] = code

    if errors:
        raise PartnerCodeError(errors)
    return cleaned


def _audit(actor: Any, action: str, code: PartnerCode, changes: dict[str, Any]) -> None:
    record_audit_event(
        action=action,
        target_type=_AUDIT_TARGET,
        target_id=code.public_id,
        target_label=code.code,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext(actor_id=actor.pk, actor_ref=f"user:{actor.pk}"),
        changes=changes,
    )


_AUDITED_FIELDS = (
    "partner_name",
    "destination",
    "expires_at",
    "max_redemptions",
    "email_domain",
)


def _snapshot(code: PartnerCode) -> dict[str, Any]:
    values = {field: getattr(code, field) for field in _AUDITED_FIELDS}
    values["expires_at"] = code.expires_at.isoformat()
    return values


def create_code(actor: Any, data: dict[str, Any]) -> PartnerCode:
    cleaned = _clean_fields(data)
    with transaction.atomic():
        code = PartnerCode(created_by=actor, **cleaned)
        if not code.code:
            code.code = derive_code(cleaned["partner_name"])
        try:
            with transaction.atomic():
                code.save()
        except IntegrityError:
            raise PartnerCodeError({"code": "That code is already in use."}) from None
        _audit(actor, "partners.code.created", code, {"code": code.code, **_snapshot(code)})
    return code


def update_code(actor: Any, code: PartnerCode, data: dict[str, Any]) -> PartnerCode:
    with transaction.atomic():
        current = PartnerCode.objects.get(pk=code.pk)
        cleaned = _clean_fields(data, instance=current)
        before = _snapshot(current)
        for field, value in cleaned.items():
            setattr(current, field, value)
        current.save(update_fields=[*cleaned, "updated_at"])
        after = _snapshot(current)
        changes = {
            field: {"before": before[field], "after": after[field]}
            for field in _AUDITED_FIELDS
            if before[field] != after[field]
        }
        if changes:
            _audit(actor, "partners.code.updated", current, changes)
    return current


def set_disabled(actor: Any, code: PartnerCode, disabled: bool) -> PartnerCode:
    with transaction.atomic():
        updated = PartnerCode.objects.filter(pk=code.pk, is_disabled=not disabled).update(
            is_disabled=disabled,
            disabled_at=timezone.now() if disabled else None,
            updated_at=timezone.now(),
        )
        code.refresh_from_db()
        if updated:
            _audit(
                actor,
                "partners.code.disabled" if disabled else "partners.code.enabled",
                code,
                {"is_disabled": {"before": not disabled, "after": disabled}},
            )
    return code
