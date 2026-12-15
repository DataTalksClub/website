from __future__ import annotations

import base64
import binascii
import json
import logging
import random
import threading
import time
from collections.abc import Callable, Container, Iterable
from datetime import timedelta
from functools import wraps
from typing import Any, NoReturn
from urllib.parse import parse_qs, urlencode, urlsplit

import requests
from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.models import EmailAddress
from allauth.account.stages import EmailVerificationStage as _AllauthEmailVerificationStage
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount import app_settings as socialaccount_app_settings
from allauth.socialaccount import signals as socialaccount_signals
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.internal import jwtkit
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialLogin
from allauth.socialaccount.providers.google import views as google_views
from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from allauth.socialaccount.providers.oauth2.client import OAuth2Error
from allauth.socialaccount.providers.oauth2.views import OAuth2CallbackView
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import update_last_login as django_update_last_login
from django.contrib.sessions.models import Session
from django.db import IntegrityError, transaction
from django.db.models import Exists, FilteredRelation, OuterRef, Q, Value
from django.db.models.functions import Upper
from django.db.models.signals import post_save
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from requests.adapters import HTTPAdapter

from accounts import signin_phases
from accounts.identity_resolution import (
    identity_state_eligible,
    resolve_durable_user,
)
from accounts.identity_values import normalize_account_email, sha256_text
from accounts.models import Token, UserSession
from accounts.services.timezones import browser_timezone_name
from accounts_ext.models import (
    AccountIdentityQuarantine,
    IdentityState,
    identity_state_of,
    identity_state_row,
    normalized_email_of,
)
from core.ttl_cache import MonotonicTTLCache
from course_management.observability import record_event

logger = logging.getLogger(__name__)

User = get_user_model()
LIVE_CONFLICT_SNAPSHOT_ID = sha256_text("live-account-link-conflict-v1")


def verified_social_emails(email_addresses: object) -> tuple[str, ...]:
    normalized: set[str] = set()
    # Callers hand this either an EmailAddress queryset or None; ``object`` is
    # the honest annotation, so the iterable is narrowed explicitly.
    entries = email_addresses if isinstance(email_addresses, Iterable) else ()
    for email_address in entries:
        if not bool(getattr(email_address, "verified", False)):
            continue
        email = normalize_account_email(getattr(email_address, "email", None))
        if email is not None:
            normalized.add(email)
    return tuple(sorted(normalized))


def verified_social_email(email_addresses: object) -> str | None:
    emails = verified_social_emails(email_addresses)
    if len(emails) != 1:
        return None
    return emails[0]


def sociallogin_email(sociallogin: object) -> str | None:
    if sociallogin is None:
        return None
    return verified_social_email(getattr(sociallogin, "email_addresses", ()))


def extract_email(response_data: object, sociallogin: object | None = None) -> str:
    """Return verified adapter evidence only.

    ``response_data`` is deliberately ignored. Provider payloads and
    notification/unverified email claims are not account ownership evidence.
    The argument remains for copied-call compatibility during the migration
    window.
    """

    del response_data
    email = sociallogin_email(sociallogin)
    if email is None:
        raise KeyError("Verified email not found in social login evidence")
    return email


def _provider_key(sociallogin: object) -> str:
    provider = getattr(getattr(sociallogin, "account", None), "provider", "")
    if not isinstance(provider, str) or not provider:
        return "unknown"
    return provider[:32]


def _provider_uid_fingerprint(sociallogin: object) -> str:
    uid = getattr(getattr(sociallogin, "account", None), "uid", "")
    return sha256_text(str(uid))


def _audit_identity_outcome(
    *,
    action: str,
    outcome: str,
    user_id: int | None,
    provider: str,
    reason: str,
) -> None:
    from core.audit import AuditWriteContext, record_audit_event

    actor_ref = f"user:{user_id}" if user_id is not None else ""
    record_audit_event(
        action=action,
        target_type="accounts.identity",
        outcome=outcome,
        context=AuditWriteContext(
            actor_id=user_id,
            actor_ref=actor_ref,
        ),
        changes={},
        metadata={
            "provider": provider,
            "reason": reason,
            "user_id": user_id,
        },
    )


def _link_succeeded_audit_fields(*, user_id: int, provider: str) -> dict[str, Any]:
    """Redacted ``AuditEvent.create`` kwargs for a first link, without the write.

    Validated exactly like ``core.audit.record_audit_event`` (stable
    identifiers, outcome, context) and redacted the same way, so the deferred
    session-cycle write inserts the identical row the immediate write would
    have.  ``id``/``created_at`` are filled by the session store.
    """

    from community_base.kernel.context import current_context

    from core.audit import (
        _AUDIT_IDENTIFIER,
        AuditWriteContext,
        _redacted_json_object,
        _redacted_label,
    )
    from core.models import AuditEvent

    action = "accounts.identity.link_succeeded"
    target_type = "accounts.identity"
    outcome = AuditEvent.Outcome.SUCCEEDED
    if not _AUDIT_IDENTIFIER.fullmatch(action):
        raise ValueError("audit action must be a stable lowercase identifier")
    if not _AUDIT_IDENTIFIER.fullmatch(target_type):
        raise ValueError("audit target type must be a stable lowercase identifier")
    if outcome not in AuditEvent.Outcome.values:
        raise ValueError("audit outcome is invalid")
    context = AuditWriteContext(
        actor_id=user_id,
        actor_ref=f"user:{user_id}",
    )
    context.validated()
    execution = context.execution or current_context()
    return {
        "actor_id": context.actor_id,
        "actor_ref": context.actor_ref,
        "api_principal_id": context.api_principal_id,
        "action": action,
        "target_type": target_type,
        "target_id": None,
        "target_label": _redacted_label(""),
        "outcome": outcome,
        "request_id": execution.request_id or "",
        "correlation_id": execution.correlation_id or "",
        "job_id": execution.job_id or "",
        "idempotency_key_hash": context.idempotency_key_hash,
        "changes": _redacted_json_object({}),
        "metadata": _redacted_json_object(
            {"provider": provider, "reason": "verified_owner", "user_id": user_id}
        ),
        "source_ip_class": context.source_ip_class,
    }


def _conflict_fingerprint(
    *,
    provider: str,
    uid_fingerprint: str,
    reason: str,
    user_ids: tuple[int, ...],
) -> str:
    component = ":".join(
        (
            provider,
            uid_fingerprint,
            reason,
            ",".join(str(user_id) for user_id in user_ids),
        )
    )
    return sha256_text(component)


def _record_link_conflict(
    *,
    sociallogin: object,
    reason: str,
    user_ids: tuple[int, ...],
) -> None:
    provider = _provider_key(sociallogin)
    fingerprint = _conflict_fingerprint(
        provider=provider,
        uid_fingerprint=_provider_uid_fingerprint(sociallogin),
        reason=reason,
        user_ids=user_ids,
    )
    AccountIdentityQuarantine.objects.get_or_create(
        fingerprint=fingerprint,
        defaults={
            "source_snapshot_id": LIVE_CONFLICT_SNAPSHOT_ID,
            "source_user_ids": list(user_ids),
            "reason_codes": [reason],
        },
    )
    _audit_identity_outcome(
        action="accounts.identity.link_conflict",
        outcome="denied",
        user_id=(user_ids[0] if len(user_ids) == 1 else None),
        provider=provider,
        reason=reason,
    )
    record_event(
        "auth.account_link_conflict",
        properties={
            "provider": provider,
            "reason": reason,
            "candidate_count": len(user_ids),
        },
    )


def _conflict_response(request: HttpRequest | None, reason: str) -> HttpResponse:
    context = {"reason": reason}
    if request is None:
        return HttpResponse(
            "We could not safely link this sign-in. Please use an existing "
            "login method or contact support.",
            status=409,
        )
    return render(
        request,
        "socialaccount/identity_conflict.html",
        context,
        status=409,
    )


def _deny_link(
    *,
    request: HttpRequest | None,
    sociallogin: object,
    reason: str,
    user_ids: tuple[int, ...] = (),
) -> NoReturn:
    """Record the conflict, then always abort the sign-in flow."""
    _record_link_conflict(
        sociallogin=sociallogin,
        reason=reason,
        user_ids=user_ids,
    )
    raise ImmediateHttpResponse(_conflict_response(request, reason))


def _is_privileged_user(user: Any) -> bool:
    return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))


def _is_signed_in_connect(
    request: HttpRequest | None,
    sociallogin: Any,
    resolved_user: Any,
) -> bool:
    """Whether ``resolved_user`` is connecting a provider from their own session.

    allauth's ``?process=connect`` flow from account settings: the signed-in
    session, not the provider's email claim, proves who the owner is.
    """

    state = getattr(sociallogin, "state", None) or {}
    if state.get("process") != "connect":
        return False
    session_user = getattr(request, "user", None)
    if session_user is None or not session_user.is_authenticated:
        return False
    signed_in = resolve_durable_user(session_user)
    return signed_in is not None and signed_in.pk == resolved_user.pk


def _account_email(user: Any) -> str | None:
    return normalized_email_of(user) or normalize_account_email(user.email)


def _any_address_claimed_by_any_account(emails: tuple[str, ...]) -> bool:
    """Whether any account holds any address in ``emails``, verified or not."""

    if not emails:
        return False
    from core.db_router import replica_reads

    user_model = get_user_model()
    upper_emails = [email.upper() for email in emails]
    account_columns = user_model.objects.annotate(email_upper=Upper("email")).filter(
        email_upper__in=upper_emails
    )
    address_rows = EmailAddress.objects.annotate(email_upper=Upper("email")).filter(
        email_upper__in=upper_emails
    )
    # One round trip for both checks.  Both EXISTS are uncorrelated, so the
    # database evaluates each once and the outer row only carries the answer;
    # an address row implies an account row (foreign key), so the outer table
    # is never empty when either check holds.
    with replica_reads():
        return (
            user_model.objects.filter(Q(Exists(account_columns)) | Q(Exists(address_rows)))
            .order_by()[:1]
            .exists()
        )


def _email_claimed_for_signup(normalized: str) -> bool:
    """Whether any account, address, or identity row already claims ``normalized``.

    One round trip with three uncorrelated indexed ``EXISTS`` branches
    (``accounts_user_email_upper_idx``, ``account_emailaddr_upper_idx``,
    ``accounts_ext_identitystate_normalized_email_770e4dd9``), matching both
    allauth's ``email_already_exists`` and ``_account_for_email``.
    """

    upper_email = normalized.upper()
    user_model = get_user_model()
    account_columns = user_model.objects.annotate(email_upper=Upper("email")).filter(
        email_upper=upper_email
    )
    address_rows = EmailAddress.objects.annotate(email_upper=Upper("email")).filter(
        email_upper=upper_email
    )
    identity_rows = IdentityState.objects.filter(normalized_email=normalized)
    return (
        user_model.objects.filter(
            Q(Exists(account_columns)) | Q(Exists(address_rows)) | Q(Exists(identity_rows))
        )
        .order_by()[:1]
        .exists()
    )


def _find_active_users_for_password_reset(email: str) -> list[Any]:
    """Active accounts eligible for a password reset on ``email``.

    Replaces allauth's two-query ``filter_users_by_email`` (including its
    unindexed ``email__iexact`` ILIKE scan) plus ``_account_for_email``'s
    two-query fallback with one indexed ``UNION ALL`` and one ``User`` fetch.
    Verified ``EmailAddress`` matches take precedence (``prefer_verified=True``),
    matching allauth's contract; mixed-case imported accounts without an
    ``EmailAddress`` row still match via ``IdentityState`` / ``UPPER(email)``.
    """

    from django.db.models import BooleanField

    normalized = normalize_account_email(email)
    if normalized is None:
        return []
    upper_email = normalized.upper()
    false_val = Value(False, output_field=BooleanField())

    address_rows = (
        EmailAddress.objects.annotate(email_upper=Upper("email"))
        .filter(email_upper=upper_email, user__is_active=True)
        .values_list("user_id", "verified")
    )
    identity_rows = (
        IdentityState.objects.filter(
            normalized_email=normalized,
            user__is_active=True,
            identity_state__in=(
                IdentityState.States.LEGACY,
                IdentityState.States.ACTIVE,
            ),
        )
        .annotate(is_verified=false_val)
        .values_list("user_id", "is_verified")
    )
    account_rows = (
        User.objects.annotate(email_upper=Upper("email"), is_verified=false_val)
        .filter(email_upper=upper_email, is_active=True)
        .filter(
            Q(
                identity__identity_state__in=(
                    IdentityState.States.LEGACY,
                    IdentityState.States.ACTIVE,
                )
            )
            | Q(identity__isnull=True)
        )
        .values_list("pk", "is_verified")
    )

    verified_pks: set[int] = set()
    all_pks: set[int] = set()
    for user_id, is_verified in address_rows.union(identity_rows, account_rows, all=True):
        all_pks.add(user_id)
        if is_verified:
            verified_pks.add(user_id)

    target_pks = verified_pks if verified_pks else all_pks
    if not target_pks:
        return []
    return list(User.objects.select_related("identity").filter(pk__in=target_pks).order_by("pk"))


def _address_claimed_by_any_account(email: str) -> bool:
    """Whether any account holds ``email``, verified or not."""

    return _any_address_claimed_by_any_account((email,))


def _candidate_users_for_verified_emails(
    emails: tuple[str, ...],
    *,
    provider: str = "",
    uid: str = "",
) -> tuple[dict[int, Any], dict[int, str]]:
    candidates_by_id, matched_email_by_id, _claimed = _candidate_users_and_claim(
        emails, provider=provider, uid=uid
    )
    return candidates_by_id, matched_email_by_id


_STANDBY_PLAN_LOCK = threading.Lock()
_STANDBY_PLANS: dict[tuple[str, str, bool, bool], tuple[str, tuple[tuple[int, Any], ...], Any]] = {}
_S_PROVIDER = "__dtc_provider_sentinel__"
_S_UID = "__dtc_uid_sentinel__"
_S_EMAIL = "__dtc_email_sentinel__"
_S_UPPER = "__dtc_upper_sentinel__"


def _single_email_standby_plan(
    using: str,
    *,
    include_social: bool,
    include_conflict: bool,
) -> tuple[str, tuple[tuple[int, Any], ...], Any]:
    """Compile and cache the single-email standby lookup SQL and row hydrator."""

    from django.db import connections
    from django.db.models import query as django_query

    get_related_populators = django_query.get_related_populators  # type: ignore[attr-defined]

    ops_module = type(connections[using].ops).__module__
    cache_key = (using, ops_module, include_social, include_conflict)
    with _STANDBY_PLAN_LOCK:
        cached = _STANDBY_PLANS.get(cache_key)
    if cached is not None:
        return cached

    identity_pks = (
        IdentityState.objects.filter(normalized_email__in=[_S_EMAIL])
        .exclude(identity_state=IdentityState.States.ABSORBED)
        .values_list("user_id", flat=True)
    )
    claim_address_pks = (
        EmailAddress.objects.annotate(email_upper=Upper("email"))
        .filter(email_upper__in=[_S_UPPER])
        .values_list("user_id", flat=True)
    )
    claim_column_pks = (
        User.objects.annotate(email_upper=Upper("email"))
        .filter(email_upper__in=[_S_UPPER])
        .values_list("pk", flat=True)
    )
    if include_social:
        social_pks = SocialAccount.objects.filter(
            provider=_S_PROVIDER,
            uid=_S_UID,
        ).values_list("user_id", flat=True)
        pk_union = social_pks.union(identity_pks, claim_address_pks, claim_column_pks, all=True)
    else:
        pk_union = identity_pks.union(claim_address_pks, claim_column_pks, all=True)

    annotations: dict[str, Any] = {
        "_dtc_verified_0": Exists(
            EmailAddress.objects.annotate(email_upper=Upper("email")).filter(
                user_id=OuterRef("pk"),
                verified=True,
                email_upper=_S_UPPER,
            )
        ),
    }
    related_fields = ["identity"]
    if include_conflict:
        annotations["_dtc_has_provider_uid_conflict"] = Exists(
            SocialAccount.objects.filter(
                provider=_S_PROVIDER,
                user_id=OuterRef("pk"),
            ).exclude(uid=_S_UID)
        )
    if include_social:
        annotations["_dtc_matched_social"] = FilteredRelation(
            "socialaccount",
            condition=Q(socialaccount__provider=_S_PROVIDER, socialaccount__uid=_S_UID),
        )
        related_fields.append("_dtc_matched_social")

    user_qs = (
        User.objects.annotate(**annotations)
        .select_related(*related_fields)
        .filter(pk__in=pk_union)
        .order_by("pk")
    )
    compiler = user_qs.query.get_compiler(using=using)
    sql, raw_params = compiler.as_sql()
    select = compiler.select
    klass_info = compiler.klass_info
    annotation_col_map = dict(compiler.annotation_col_map or {})
    assert klass_info is not None
    model_cls = klass_info["model"]
    select_fields = klass_info["select_fields"]
    model_start, model_end = select_fields[0], select_fields[-1] + 1
    init_list = [f[0].target.attname for f in select[model_start:model_end]]
    related_populators = get_related_populators(klass_info, select, using)

    param_slots: list[tuple[int, Any]] = []
    for item in raw_params:
        if item == _S_PROVIDER:
            param_slots.append((1, None))
        elif item == _S_UID:
            param_slots.append((2, None))
        elif item == _S_EMAIL:
            param_slots.append((3, None))
        elif item == _S_UPPER:
            param_slots.append((4, None))
        else:
            param_slots.append((0, item))

    def hydrate(rows: list[tuple[Any, ...]]) -> list[Any]:
        if not rows:
            return []
        hydrated: list[Any] = []
        for row in compiler.results_iter([rows]):
            obj = model_cls.from_db(using, init_list, row[model_start:model_end])
            for rel_populator in related_populators:
                rel_populator.populate(row, obj)
            for attr_name, col_pos in annotation_col_map.items():
                setattr(obj, attr_name, row[col_pos])
            hydrated.append(obj)
        return hydrated

    plan = (sql, tuple(param_slots), hydrate)
    with _STANDBY_PLAN_LOCK:
        _STANDBY_PLANS[cache_key] = plan
    return plan


def _execute_single_email_standby_lookup(
    email: str,
    *,
    provider: str,
    uid: str,
    include_social: bool,
) -> list[Any]:
    from django.db import connections
    from django.db import router as django_router

    from core.db_router import replica_reads

    upper_email = email.upper()
    include_conflict = bool(provider and uid)
    with replica_reads():
        using = django_router.db_for_read(User)
        sql, param_slots, hydrate = _single_email_standby_plan(
            using,
            include_social=include_social and include_conflict,
            include_conflict=include_conflict,
        )
        values = (None, provider, uid, email, upper_email)
        params = [const if kind == 0 else values[kind] for kind, const in param_slots]
        with connections[using].cursor() as cursor:
            cursor.execute(sql, params)
            rows = cursor.fetchall()
    return hydrate(rows)


def _classify_candidate_users(
    users: list[Any],
    emails: tuple[str, ...],
    *,
    provider: str,
    uid: str,
) -> tuple[dict[int, Any], dict[int, str], bool]:
    email_set = set(emails)
    candidates_by_id: dict[int, Any] = {}
    matched_email_by_id: dict[int, str] = {}
    absorbed = IdentityState.States.ABSORBED
    for user in users:
        if provider and uid:
            user._dtc_conflict_provider = provider
            user._dtc_conflict_uid = uid
        verified_matches = {
            email
            for index, email in enumerate(emails)
            if getattr(user, f"_dtc_verified_{index}", False)
        }
        account_email = _account_email(user)
        # An absorbed account matches only through its verified address, as
        # before (the claim branches can fetch it by column).
        account_match = (
            account_email
            if account_email in email_set
            and identity_state_of(user) != absorbed
            and (not user.has_usable_password() or _is_unclaimed_password_signup(user))
            else None
        )
        matched_for_user = [
            email for email in emails if email in verified_matches or email == account_match
        ]
        if matched_for_user:
            candidates_by_id[user.pk] = user
            matched_email_by_id[user.pk] = matched_for_user[0]
    return candidates_by_id, matched_email_by_id, bool(users)


def preload_socialaccount_or_candidates(
    sociallogin: Any,
    *,
    provider: str,
    uid: str,
    emails: tuple[str, ...],
) -> None:
    """Resolve ``(provider, uid)`` and verified-email candidates in one standby query."""

    if not uid or not emails:
        return
    if len(emails) == 1:
        users = _execute_single_email_standby_lookup(
            emails[0],
            provider=provider,
            uid=uid,
            include_social=True,
        )
        for user in users:
            matched_social = getattr(user, "_dtc_matched_social", None)
            if matched_social is not None and getattr(matched_social, "pk", None) is not None:
                matched_social.user = user
                matched_social._dtc_has_provider_uid_conflict = bool(
                    getattr(user, "_dtc_has_provider_uid_conflict", False)
                )
                sociallogin._dtc_preloaded_socialaccount = matched_social
                return
        candidates_by_id, matched_email_by_id, any_claim = _classify_candidate_users(
            users,
            emails,
            provider=provider,
            uid=uid,
        )
        sociallogin._dtc_preloaded_socialaccount_miss = (provider, uid)
        sociallogin._dtc_preloaded_candidates = (
            emails,
            provider,
            uid,
            candidates_by_id,
            matched_email_by_id,
            any_claim,
        )
        return

    account = lookup_socialaccount_with_conflict(provider, uid)
    if account is not None:
        sociallogin._dtc_preloaded_socialaccount = account
        return
    sociallogin._dtc_preloaded_socialaccount_miss = (provider, uid)
    candidates_by_id, matched_email_by_id, any_claim = _candidate_users_and_claim(
        emails,
        provider=provider,
        uid=uid,
    )
    sociallogin._dtc_preloaded_candidates = (
        emails,
        provider,
        uid,
        candidates_by_id,
        matched_email_by_id,
        any_claim,
    )


def _candidate_users_and_claim(
    emails: tuple[str, ...],
    *,
    provider: str = "",
    uid: str = "",
) -> tuple[dict[int, Any], dict[int, str], bool]:
    """Accounts that claim any address in ``emails``, however this site came to hold them."""

    if not emails:
        return {}, {}, False

    if len(emails) == 1:
        users = _execute_single_email_standby_lookup(
            emails[0],
            provider=provider,
            uid=uid,
            include_social=False,
        )
        return _classify_candidate_users(users, emails, provider=provider, uid=uid)

    upper_emails = [email.upper() for email in emails]
    identity_pks = (
        IdentityState.objects.filter(normalized_email__in=emails)
        .exclude(identity_state=IdentityState.States.ABSORBED)
        .values_list("user_id", flat=True)
    )
    claim_address_pks = (
        EmailAddress.objects.annotate(email_upper=Upper("email"))
        .filter(email_upper__in=upper_emails)
        .values_list("user_id", flat=True)
    )
    claim_column_pks = (
        User.objects.annotate(email_upper=Upper("email"))
        .filter(email_upper__in=upper_emails)
        .values_list("pk", flat=True)
    )

    from core.db_router import replica_reads

    with replica_reads():
        pk_union = identity_pks.union(claim_address_pks, claim_column_pks, all=True)
        user_qs = User.objects.select_related("identity").filter(pk__in=pk_union).order_by("pk")
        for index, email in enumerate(emails):
            user_qs = user_qs.annotate(
                **{
                    f"_dtc_verified_{index}": Exists(
                        EmailAddress.objects.annotate(email_upper=Upper("email")).filter(
                            user_id=OuterRef("pk"),
                            verified=True,
                            email_upper=email.upper(),
                        )
                    )
                }
            )
        if provider and uid:
            sibling_account = SocialAccount.objects.filter(
                provider=provider,
                user_id=OuterRef("pk"),
            ).exclude(uid=uid)
            user_qs = user_qs.annotate(
                _dtc_has_provider_uid_conflict=Exists(sibling_account),
            )
        users = list(user_qs)
    return _classify_candidate_users(users, emails, provider=provider, uid=uid)


def _candidate_users_for_verified_email(email: str) -> tuple[Any, ...]:
    candidates_by_id, _ = _candidate_users_for_verified_emails((email,))
    return tuple(candidates_by_id[pk] for pk in sorted(candidates_by_id))


def _is_unclaimed_password_signup(user: Any) -> bool:
    """A password signup whose address was never verified and never used.

    Mandatory email verification keeps such an account from signing in, so
    ``last_login`` stays empty.  It may be the address owner who never
    clicked the link, or someone who typed another person's address.  Either
    way the provider's verified address is the stronger proof: the sign-in
    takes the account over and clears the password nobody proved
    (``_claim_unverified_password_signup``).
    """

    if not user.has_usable_password() or user.last_login is not None:
        return False
    cached = getattr(user, "_dtc_unclaimed_password_signup", None)
    if isinstance(cached, bool):
        return cached
    if getattr(user, "_dtc_verified_0", False):
        user._dtc_unclaimed_password_signup = False
        return False
    from core.db_router import replica_reads

    with replica_reads():
        result = not EmailAddress.objects.filter(user_id=user.pk, verified=True).exists()
    user._dtc_unclaimed_password_signup = result
    return result


def _claim_unverified_password_signup(
    user: Any, email: str, *, unclaimed: bool | None = None
) -> None:
    if unclaimed is None:
        unclaimed = _is_unclaimed_password_signup(user)
    if not unclaimed:
        return
    user.set_unusable_password()
    user.save(update_fields=["password"])
    address = EmailAddress.objects.filter(user_id=user.pk, email__iexact=email).first()
    if address is None:
        EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    elif not address.verified:
        address.verified = True
        address.save(update_fields=["verified"])


def _stale_user_session_keys(request: Any, user: Any) -> list[str]:
    """Keys of this account's sessions other than the current one, read-only.

    ``pre_social_login`` calls this before the first write, so the read rides
    the standby; the deletes stay in ``link``'s transaction.  A session minted
    by a concurrent sign-in between this read and the link survives the flush
    -- the same window the guarded identity updates already accept, and the
    conditional unique constraint backstops.
    """

    session = getattr(request, "session", None)
    if session is None:
        return []
    from core.db_router import replica_reads

    current_session_key = getattr(session, "session_key", None)
    stale_qs = UserSession.objects.filter(user_id=user.pk)
    if current_session_key:
        stale_qs = stale_qs.exclude(session_key=current_session_key)
    with replica_reads():
        return list(stale_qs.values_list("session_key", flat=True))


def _flush_other_user_sessions(
    request: Any, user: Any, *, stale_keys: list[str] | None = None
) -> None:
    """Revoke existing database sessions for the account before first link."""

    if stale_keys is None:
        stale_keys = _stale_user_session_keys(request, user)
    if stale_keys:
        Session.objects.filter(session_key__in=stale_keys).delete()
        UserSession.objects.filter(session_key__in=stale_keys).delete()


def _has_unresolved_email_collision(*, email: str, user_id: int) -> bool:
    """Would activating ``email`` on ``user_id`` collide with another account?

    ``normalized_email`` is written by the accounts_ext save receiver, so for
    every account this site created the indexed equality below is the whole
    answer.  A bulk import that writes rows without going through the model
    leaves the key empty (or the identity row absent entirely), so those rows
    are still compared by address.  All three checks ride one round trip as
    uncorrelated ``EXISTS`` branches -- each keeps its own indexed plan --
    instead of an ``EXISTS`` plus a ``UNION`` plus a row fetch.  The scan this
    replaces read all ~20,000 account rows on every first sign-in.
    """

    active_match = (
        User.objects.exclude(pk=user_id)
        .exclude(identity__identity_state=IdentityState.States.ABSORBED)
        .filter(identity__normalized_email=email)
    )
    # Identity rows with an empty key come from the ``normalized_email``
    # index; the address itself is compared with the same UPPER index the
    # account-column branch uses (``normalize`` is strip + casefold, which is
    # UPPER for address characters).  Absorbed rows stay excluded.
    # ``email__iexact`` would be an ILIKE sequential scan over all accounts
    # (179 ms on 35k rows in prod copy); the UPPER equality below rides the
    # existing ``accounts_user_email_upper_idx`` (0.04 ms).
    upper_email = email.upper()
    empty_key_match = (
        User.objects.exclude(pk=user_id)
        .exclude(identity__identity_state=IdentityState.States.ABSORBED)
        .filter(
            Q(identity__normalized_email__isnull=True) | Q(identity__normalized_email=""),
        )
        .annotate(email_upper=Upper("email"))
        .filter(email_upper=upper_email)
    )
    # Row-less accounts have no state to exclude; the anti-join is key-only.
    rowless_match = (
        User.objects.exclude(pk=user_id)
        .filter(~Exists(IdentityState.objects.filter(user_id=OuterRef("pk"))))
        .annotate(email_upper=Upper("email"))
        .filter(email_upper=upper_email)
    )
    from core.db_router import replica_reads

    with replica_reads():
        return (
            User.objects.filter(
                Q(Exists(active_match)) | Q(Exists(empty_key_match)) | Q(Exists(rowless_match))
            )
            .order_by()[:1]
            .exists()
        )


def _activate_first_link_in_one_statement(
    request: Any,
    sociallogin: Any,
    user: Any,
    email: str,
    browser_timezone: str = "",
) -> Any:
    """First link in one autocommitted CTE (no BEGIN, one primary statement).

    The common first link (imported member, unusable password, no token
    storage) writes Identity, User and SocialAccount atomically in a single
    data-modifying ``WITH``: one primary round trip instead of a transaction
    with three writes.  The same CAS WHERE clauses and unique constraints
    fail closed (0 rows or a unique violation raises IntegrityError, surfaced
    as the same 409 as the transaction path when ``linked`` is False), so
    auth/security invariants are unchanged; rare shapes (password takeover,
    token storage) keep the old transaction path.  ``last_login`` is not
    written here (it rides in the session's own write at the response via
    ``update_last_login``), and other sessions + the success audit ride there
    too (no standby SELECT first).  PostgreSQL only: elsewhere the caller
    keeps the old transaction path (SQLite has no data-modifying CTEs).
    """

    import json as _json

    from allauth.socialaccount.signals import social_account_added
    from django.db import IntegrityError, connections, router

    from accounts_ext.models import IdentityState

    current = user

    # The backend check runs before any read: on other backends the caller
    # falls back to ``_activate_verified_identity``, whose CAS UPDATEs fail
    # closed with the same 409 -- and no read here may run outside the
    # transaction that rolls it back (a stale-identity probe must not leak
    # its write).
    from django.db import router as _router

    from accounts.session_store import combined_cycle_write

    if not combined_cycle_write(_router.db_for_write(current.__class__)):
        return None  # caller falls back to _activate_verified_identity

    current_state = identity_state_row(current)
    if current_state is not None and current_state.identity_state in {
        IdentityState.States.ABSORBED,
        IdentityState.States.QUARANTINED,
    }:
        raise IntegrityError("identity is unavailable")

    account = getattr(sociallogin, "account", None)
    provider = getattr(account, "provider", "") or ""
    uid = getattr(account, "uid", "") or ""
    extra_data = getattr(account, "extra_data", {}) or {}
    if not provider or not uid:
        raise IntegrityError("provider identity is unavailable")

    using = router.db_for_write(current.__class__)
    connection = connections[using]
    ops = connection.ops
    users = ops.quote_name(current._meta.db_table)
    identities = ops.quote_name(IdentityState._meta.db_table)
    from allauth.socialaccount.models import SocialAccount

    social_table = ops.quote_name(SocialAccount._meta.db_table)

    now = timezone.now()
    now_db = ops.adapt_datetimefield_value(now)
    extra_json = _json.dumps(extra_data, sort_keys=True, separators=(",", ":"))

    # User UPDATE always runs for CAS (email + is_active unchanged check),
    # even when email/timezone need no change; last_login rides in the
    # session CTE (update_last_login defers it, no extra round trip).
    set_clauses = ["email = %s"]
    set_params: list[Any] = [current.email or email]
    if browser_timezone and not getattr(current, "preferred_timezone", ""):
        set_clauses.append("preferred_timezone = %s")
        set_params.append(browser_timezone)
    set_sql = ", ".join(set_clauses)

    if current_state is None:
        # Row-less bulk-created account: INSERT its identity row directly.
        sql = (
            f"WITH new_identity AS ("
            f"INSERT INTO {identities} (user_id, normalized_email, identity_state) "
            "VALUES (%s, %s, 'active') RETURNING user_id"
            f"), updated_user AS ("
            f"UPDATE {users} SET {set_sql} "
            "WHERE id = %s AND email = %s AND is_active = %s "
            "RETURNING id"
            f"), inserted_account AS ("
            f"INSERT INTO {social_table} "
            "(user_id, provider, uid, last_login, date_joined, extra_data) "
            "SELECT %s, %s, %s, %s, %s, %s FROM new_identity JOIN updated_user ON TRUE "
            "RETURNING id"
            ") SELECT (SELECT COUNT(*) FROM new_identity), "
            "(SELECT COUNT(*) FROM updated_user), "
            "(SELECT COUNT(*) FROM inserted_account), "
            "(SELECT id FROM inserted_account)"
        )
        params: list[Any] = [
            current.pk,
            email,
            *set_params,
            current.pk,
            current.email,
            current.is_active,
            current.pk,
            provider,
            uid,
            now_db,
            now_db,
            extra_json,
        ]
    else:
        sql = (
            f"WITH updated_identity AS ("
            f"UPDATE {identities} SET normalized_email = %s, identity_state = 'active' "
            "WHERE user_id = %s AND normalized_email IS NOT DISTINCT FROM %s "
            "AND identity_state = %s "
            "RETURNING user_id"
            f"), updated_user AS ("
            f"UPDATE {users} SET {set_sql} "
            "WHERE id = %s AND email = %s AND is_active = %s "
            "RETURNING id"
            f"), inserted_account AS ("
            f"INSERT INTO {social_table} "
            "(user_id, provider, uid, last_login, date_joined, extra_data) "
            "SELECT %s, %s, %s, %s, %s, %s FROM updated_identity JOIN updated_user ON TRUE "
            "RETURNING id"
            ") SELECT (SELECT COUNT(*) FROM updated_identity), "
            "(SELECT COUNT(*) FROM updated_user), "
            "(SELECT COUNT(*) FROM inserted_account), "
            "(SELECT id FROM inserted_account)"
        )
        params = [
            email,
            current.pk,
            current_state.normalized_email,
            current_state.identity_state,
            *set_params,
            current.pk,
            current.email,
            current.is_active,
            current.pk,
            provider,
            uid,
            now_db,
            now_db,
            extra_json,
        ]

    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()
    except IntegrityError:
        # Unique violation (concurrent duplicate (provider, uid) or identity
        # unique): fail closed as the same 409 the transaction path raises
        # when linked is False (no wrong link, no 200).
        raise
    if row is None or row[0] != 1 or row[1] != 1 or row[2] != 1 or row[3] is None:
        # CAS guards (0 rows): another writer moved the identity or account.
        raise IntegrityError("identity changed during activation")

    # In-memory rows with the written values (no second SELECT, same as the
    # transaction path).
    if "preferred_timezone" in set_sql and browser_timezone:
        current.preferred_timezone = browser_timezone
    # Email unchanged when already equal (common); still set for safety.
    if not getattr(current, "email", None):
        current.email = email
    if current_state is not None:
        current_state.normalized_email = email
        current_state.identity_state = IdentityState.States.ACTIVE

    # Link (no ORM save, no extra primary statement): point the social
    # account at the user, mark is_existing without another primary SELECT,
    # send the same signals/notices as _connect_social_account (minus its
    # save, whose post_save does nothing for private models).
    from allauth.socialaccount.adapter import get_adapter as get_socialaccount_adapter

    sociallogin.user = current
    sociallogin.account.user = current
    # The CTE inserted the row and returned its id: no extra SELECT.
    inserted_pk = row[3]
    sociallogin.account.pk = inserted_pk
    sociallogin.account.id = inserted_pk
    # Mirror the ORM insert; allauth do_connect checks _state.adding to
    # avoid a second write.
    sociallogin.account.date_joined = now
    sociallogin.account.last_login = now
    sociallogin.account._state.adding = False
    sociallogin.account._state.db = using
    sociallogin._dtc_loaded_user_pk = current.pk  # type: ignore[attr-defined]
    social_account_added.send(sender=type(sociallogin), request=request, sociallogin=sociallogin)
    get_socialaccount_adapter().send_notification_mail(
        "socialaccount/email/account_connected",
        current,
        context={"account": sociallogin.account, "provider": sociallogin.account.get_provider()},
    )
    # Other sessions ride in the session's own write (no standby SELECT).
    current._dtc_deferred_flush_user_id = current.pk  # type: ignore[attr-defined]
    return current


def _activate_verified_identity(
    user: Any,
    email: str,
    *,
    link: Callable[[Any, bool], None] | None = None,
    stamp_login: bool = False,
    browser_timezone: str = "",
    unclaimed_password_signup: bool | None = None,
    preloaded: bool = False,
) -> Any:
    # The identity columns now live on the identity row, so the old
    # single-row compare-and-swap becomes two guarded updates inside one
    # transaction: either both commit, or a failed guard rolls both back --
    # the same "nothing moved unless everything matched" contract.
    #
    # ``link(current, unclaimed_password_signup)`` runs in the same
    # transaction once both guarded updates matched (intake 921b7eb3: the
    # first link wrote in two transactions).  The caller decides
    # ``unclaimed_password_signup`` on the standby before the transaction
    # (``None`` computes it here, on the primary, as before); it must be
    # decided before ``stamp_login`` folds ``last_login`` into the account
    # UPDATE (one statement fewer than the login's own UPDATE), because an
    # empty ``last_login`` is part of that decision.  Likewise the caller
    # runs ``_has_unresolved_email_collision`` on the standby first: a race
    # that slips between that read and the guarded updates below fails
    # closed, through the state check here, the compare-and-swap ``WHERE``
    # clauses on both UPDATEs, and the conditional unique constraint
    # ``accounts_active_normalized_email_unique`` on the identity UPDATE.
    # When ``preloaded=True`` and the caller already fetched ``user`` with
    # its ``identity`` row on the standby, skip the redundant primary SELECT
    # and let the CAS UPDATEs verify freshness directly.  The returned
    # account is the row with the written values, not a second SELECT.
    with transaction.atomic():
        preloaded_state = identity_state_row(user) if preloaded else None
        if preloaded and preloaded_state is not None:
            current = user
            current_state = preloaded_state
        else:
            current = User.objects.select_related("identity").get(pk=user.pk)
            current_state = identity_state_row(current)
        if current_state is not None and current_state.identity_state in {
            IdentityState.States.ABSORBED,
            IdentityState.States.QUARANTINED,
        }:
            raise IntegrityError("identity is unavailable")
        if unclaimed_password_signup is None:
            unclaimed_password_signup = link is not None and _is_unclaimed_password_signup(current)
        if current_state is None:
            # A row-less bulk-created account has no state to compare
            # against; create its identity row directly.
            IdentityState.objects.create(
                user_id=current.pk,
                normalized_email=email,
                identity_state=IdentityState.States.ACTIVE,
            )
            identity_updated = 1
        else:
            identity_updated = IdentityState.objects.filter(
                user_id=current.pk,
                normalized_email=current_state.normalized_email,
                identity_state=current_state.identity_state,
            ).update(
                normalized_email=email,
                identity_state=IdentityState.States.ACTIVE,
            )
        written: dict[str, Any] = {"email": current.email or email}
        if stamp_login:
            written["last_login"] = timezone.now()
        if browser_timezone and not current.preferred_timezone:
            # A first link has no saved zone yet: the browser's rides along.
            written["preferred_timezone"] = browser_timezone
        user_updated = User.objects.filter(
            pk=current.pk,
            email=current.email,
            is_active=current.is_active,
        ).update(**written)
        if identity_updated != 1 or user_updated != 1:
            raise IntegrityError("identity changed during activation")
        for field_name, value in written.items():
            setattr(current, field_name, value)
        if current_state is not None:
            current_state.normalized_email = email
            current_state.identity_state = IdentityState.States.ACTIVE
        if link is not None:
            link(current, unclaimed_password_signup)
        return current


def _connect_social_account(request: Any, sociallogin: SocialLogin, user: Any) -> None:
    """``SocialLogin.connect`` without its full ``User`` save (intake 921b7eb3).

    allauth's ``connect`` saves every column of the account (and with it the
    identity row's save receiver: a savepoint, a read and an UPDATE) only to
    point the new social account at it.  Here the account is the row
    ``_activate_verified_identity`` just read and updated in this
    transaction, so only the social account (and its token, when tokens are
    stored) is written.  ``social_account_added`` is still sent and the
    "account connected" notice still goes through the adapter, as in
    ``connect``.
    """

    from allauth.socialaccount.adapter import get_adapter as get_socialaccount_adapter

    sociallogin.user = user
    sociallogin.account.user = user
    sociallogin.account.save()
    if socialaccount_app_settings.STORE_TOKENS and sociallogin.token:
        sociallogin.token.account = sociallogin.account
        sociallogin.token.save()
    # Read and written in this request's transaction: ``is_existing`` need
    # not ask the primary again.
    sociallogin._dtc_loaded_user_pk = user.pk  # type: ignore[attr-defined]
    socialaccount_signals.social_account_added.send(
        sender=SocialLogin, request=request, sociallogin=sociallogin
    )
    get_socialaccount_adapter().send_notification_mail(
        "socialaccount/email/account_connected",
        user,
        context={"account": sociallogin.account, "provider": sociallogin.account.get_provider()},
    )


def _signup_email_addresses(
    request: Any, user: Any, provider_addresses: Iterable[Any], *, unclaimed: frozenset[str]
) -> tuple[list[Any], Any]:
    """``allauth.account.utils.setup_user_email``'s choice, with one lookup at most.

    The same candidates in the same order (a stashed verified address, the
    account email, then the provider's), cleaned up exactly as
    ``cleanup_email_addresses`` does; only the "already held by an account"
    question is answered from one query for every address not in
    ``unclaimed`` instead of one query per address.
    """

    from allauth.account import app_settings as account_settings
    from allauth.account.adapter import get_adapter as get_account_adapter
    from allauth.account.utils import user_email, valid_email_or_none

    adapter = get_account_adapter()
    candidates: list[Any] = []
    stashed_email = adapter.unstash_verified_email(request)
    if stashed_email:
        candidates.append(
            EmailAddress(user=user, email=stashed_email.lower(), primary=True, verified=True)
        )
    email = user_email(user)
    if email:
        candidates.append(
            EmailAddress(user=user, email=email.lower(), primary=True, verified=False)
        )
    candidates.extend(provider_addresses)

    valid = [(valid_email_or_none(address.email), address) for address in candidates]
    unique_email = account_settings.UNIQUE_EMAIL
    strict = account_settings.PREVENT_ENUMERATION == "strict"
    to_check = {value for value, _address in valid if value and value not in unclaimed}
    held: set[str] = set()
    held_verified: set[str] = set()
    if unique_email and to_check:
        from core.db_router import replica_reads

        with replica_reads():
            held_rows = list(
                EmailAddress.objects.lookup(sorted(to_check)).values_list("email", "verified")
            )
        for held_email, verified in held_rows:
            held.add(held_email.lower())
            if verified:
                held_verified.add(held_email.lower())

    by_email: dict[str, Any] = {}
    primary_addresses = []
    verified_addresses = []
    primary_verified_addresses = []
    for value, address in valid:
        if not value:
            continue
        address.email = value
        if unique_email and not strict and value in held:
            continue
        if unique_email and strict and address.verified and value in held_verified:
            continue
        kept = by_email.get(value)
        if kept:
            kept.primary = kept.primary or address.primary
            kept.verified = kept.verified or address.verified
        else:
            kept = address
            kept.verified = kept.verified or adapter.is_email_verified(request, kept.email)
            by_email[value] = kept
        if kept.primary:
            primary_addresses.append(kept)
            if kept.verified:
                primary_verified_addresses.append(kept)
        if kept.verified:
            verified_addresses.append(kept)
    if primary_verified_addresses:
        primary = primary_verified_addresses[0]
    elif verified_addresses:
        primary = verified_addresses[0]
    elif primary_addresses:
        primary = primary_addresses[0]
    elif by_email:
        primary = next(iter(by_email.values()))
    else:
        primary = None
    for kept in by_email.values():
        kept.primary = primary.email.lower() == kept.email.lower()
    return list(by_email.values()), primary


def _provider_uid_conflicts(sociallogin: object, user: Any) -> bool:
    account = getattr(sociallogin, "account", None)
    provider = getattr(account, "provider", "")
    uid = getattr(account, "uid", "")
    if not provider or not uid:
        return True
    # Returning sign-ins already annotated this exact EXISTS probe onto the
    # SocialAccount lookup when ``user`` was not absorbed into another survivor.
    if (
        account is not None
        and getattr(account, "user_id", None) == user.pk
        and hasattr(account, "_dtc_has_provider_uid_conflict")
    ):
        return bool(account._dtc_has_provider_uid_conflict)
    # First-link sign-ins annotate the same EXISTS probe onto the candidate
    # user lookup when ``user`` was not absorbed into another survivor.
    if (
        hasattr(user, "_dtc_has_provider_uid_conflict")
        and getattr(user, "_dtc_conflict_provider", "") == provider
        and getattr(user, "_dtc_conflict_uid", "") == uid
    ):
        return bool(user._dtc_has_provider_uid_conflict)
    # One indexed probe: does this account hold another identity at the
    # provider?  The other direction -- this provider identity held by another
    # account -- needs no query: (provider, uid) is unique, and the lookup
    # just before this check already answered it.  A returning login found the
    # row (so no other row holds this uid); a first link missed it (so no row
    # holds it at all).  A concurrent insert in between would hit the unique
    # constraint on save, which fails closed.
    from core.db_router import replica_reads

    with replica_reads():
        return (
            SocialAccount.objects.filter(provider=provider, user_id=user.pk)
            .exclude(uid=uid)
            .exists()
        )


#: allauth's email templates -> the site's package mail purposes
#: (``email_templates/<purpose>.md``, published to Relay by
#: ``import_mail_templates``).  allauth renders nothing itself: each send
#: becomes one durable package delivery, like every other site email.
ACCOUNT_MAIL_PURPOSES = {
    "account/email/email_confirmation_signup": "account-verify-email",
    "account/email/email_confirmation": "account-verify-email",
    "account/email/password_reset_key": "account-password-reset",
    "account/email/account_already_exists": "account-already-exists",
    "account/email/password_changed": "account-password-changed",
    "account/email/password_set": "account-password-changed",
    "account/email/password_reset": "account-password-changed",
}
_PASSWORD_ACTIONS = {
    "account/email/password_changed": "changed",
    "account/email/password_set": "set",
    "account/email/password_reset": "reset",
}


def _resolve_account_mail_meta(
    purpose: str, *, category: str = "account", to: str = "", user: Any = None
) -> tuple[int, bool, str]:
    """Resolve template version and mail preference once (standby-safe before writes)."""

    from community_base.kernel.conf import get as cb_get
    from community_base.kernel.hooks import resolve as cb_resolve
    from community_base.mail.service import _preference_decision, _template_version

    from core.db_router import replica_reads

    with replica_reads():
        template_version = _template_version(purpose)
        resolver = cb_get("MAIL_PREFERENCE_RESOLVER")
        resolver = cb_resolve(resolver) if isinstance(resolver, str) else resolver
        decision = resolver(
            purpose=purpose,
            category=category or None,
            to=to,
            user=user,
        )
    allowed, reason = _preference_decision(decision)
    return template_version, allowed, reason


def _send_account_package_mail(
    *,
    purpose: str,
    to: str,
    context: dict[str, Any],
    idempotency_key: str,
    category: str = "account",
    user: Any = None,
    extra: dict[str, Any] | None = None,
) -> Any:
    """Durable account mail enqueue in one PostgreSQL CTE statement.

    ``AccountAdapter.send_mail`` always generates a fresh UUID idempotency key,
    so the pre-existence SELECTs on ``EmailDelivery`` and ``JobIntent`` and the
    nested savepoint inside ``community_base.mail.send`` are pure overhead.
    On PostgreSQL this writes both ``JobIntent`` and ``EmailDelivery`` in one
    data-modifying ``WITH`` statement (autocommitted outside a transaction),
    then submits the job via ``_best_effort_submit`` with the exact same
    semantics as ``dispatch_after_commit``.  On SQLite it runs the two direct
    INSERTs without pre-check SELECTs or savepoints.
    """

    import json
    import uuid

    from community_base.jobs.backends import is_parallel_handler
    from community_base.jobs.dispatch import (
        _best_effort_submit,
        hash_key,
        hash_payload,
    )
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler
    from community_base.kernel.conf import get as cb_get
    from community_base.kernel.context import current_context
    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import (
        _context_hash,
        _transport_options,
    )
    from django.db import DEFAULT_DB_ALIAS, connections

    handler = "cb_mail.deliver"
    get_handler(handler)

    pre_resolved = getattr(user, "_dtc_mail_meta", None) if user is not None else None
    if isinstance(pre_resolved, tuple) and len(pre_resolved) == 4 and pre_resolved[0] == purpose:
        delattr(user, "_dtc_mail_meta")
        _, template_version, allowed, reason = pre_resolved
    else:
        template_version, allowed, reason = _resolve_account_mail_meta(
            purpose, category=category, to=to, user=user
        )
    transport_options = _transport_options(extra)
    context_hash = _context_hash(context)
    recipient_user_id = getattr(user, "pk", None)
    delivery_id = uuid.uuid4()
    using = DEFAULT_DB_ALIAS
    connection = connections[using]

    if not allowed:
        return EmailDelivery.objects.using(using).create(
            id=delivery_id,
            idempotency_key=idempotency_key,
            purpose=purpose,
            category=category,
            template_key=purpose,
            template_version=template_version,
            recipient_email=to,
            recipient_user_id=recipient_user_id,
            context_hash=context_hash,
            context_data=dict(context),
            transport_options=transport_options,
            sender_id="",
            state=EmailDelivery.State.SUPPRESSED,
            reason_code=reason,
            job=None,
            related_object_type="",
            related_object_id="",
        )

    now = timezone.now()
    job_id = uuid.uuid4()
    job_payload = {"delivery_id": str(delivery_id)}
    key_hash = hash_key(f"mail:{idempotency_key}")
    payload_hash = hash_payload(job_payload)
    correlation_id = current_context().correlation_id or ""
    deferred = handler in cb_get("JOBS_DEFERRED_HANDLERS") or is_parallel_handler(handler)

    from accounts.session_store import combined_cycle_write

    if combined_cycle_write(using):
        ops = connection.ops
        jobs_table = ops.quote_name(JobIntent._meta.db_table)
        delivery_table = ops.quote_name(EmailDelivery._meta.db_table)
        now_db = ops.adapt_datetimefield_value(now)
        sql = (
            f"WITH job AS ("
            f"INSERT INTO {jobs_table} ("
            '"id", "handler", "key_hash", "payload", "payload_hash", '
            '"status", "attempts", "max_attempts", "available_at", '
            '"lease_token", "lease_expires_at", "correlation_id", '
            '"external_id", "last_error", "created_at", "updated_at"'
            ") VALUES ("
            "%s::uuid, %s, %s, %s::jsonb, %s, "
            "%s, %s, %s, %s, "
            "NULL, NULL, %s, "
            "%s, %s, %s, %s"
            ') RETURNING "id") '
            f"INSERT INTO {delivery_table} ("
            '"id", "idempotency_key", "purpose", "category", "template_key", '
            '"template_version", "recipient_email", "recipient_user_id", '
            '"context_hash", "context_data", "transport_options", "sender_id", '
            '"state", "external_message_id", "reason_code", "job_id", '
            '"related_object_type", "related_object_id", "created_at", "updated_at"'
            ") SELECT "
            "%s::uuid, %s, %s, %s, %s, "
            "%s, %s, %s, "
            "%s, %s::jsonb, %s::jsonb, %s, "
            '%s, %s, %s, job."id", '
            "%s, %s, %s, %s FROM job"
        )
        params = [
            str(job_id),
            handler,
            key_hash,
            json.dumps(job_payload, sort_keys=True, separators=(",", ":")),
            payload_hash,
            JobIntent.Status.PENDING,
            0,
            5,
            now_db,
            correlation_id,
            "",
            "",
            now_db,
            now_db,
            str(delivery_id),
            idempotency_key,
            purpose,
            category,
            purpose,
            template_version,
            to,
            recipient_user_id,
            context_hash,
            json.dumps(dict(context)),
            json.dumps(transport_options),
            "",
            EmailDelivery.State.PENDING,
            "",
            "",
            "",
            "",
            now_db,
            now_db,
        ]
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
    else:
        job = JobIntent.objects.using(using).create(
            id=job_id,
            handler=handler,
            key_hash=key_hash,
            payload=job_payload,
            payload_hash=payload_hash,
            status=JobIntent.Status.PENDING,
            attempts=0,
            max_attempts=5,
            available_at=now,
            correlation_id=correlation_id,
        )
        EmailDelivery.objects.using(using).create(
            id=delivery_id,
            idempotency_key=idempotency_key,
            purpose=purpose,
            category=category,
            template_key=purpose,
            template_version=template_version,
            recipient_email=to,
            recipient_user_id=recipient_user_id,
            context_hash=context_hash,
            context_data=dict(context),
            transport_options=transport_options,
            sender_id="",
            state=EmailDelivery.State.PENDING,
            reason_code="",
            job=job,
            related_object_type="",
            related_object_id="",
        )

    if not deferred:
        if connection.in_atomic_block:
            transaction.on_commit(
                lambda: _best_effort_submit(job_id),
                using=using,
                robust=True,
            )
        else:
            _best_effort_submit(job_id)
    return delivery_id


_INSERT_TEMPLATE_LOCK = threading.Lock()
_INSERT_TEMPLATES: dict[tuple[Any, ...], tuple[str, tuple[Any, ...]]] = {}


def _fast_compile_insert(
    instance: Any,
    *,
    using: str,
    references: dict[str, str] | None = None,
    source: str | None = None,
    returning: str = "",
) -> tuple[str, list[Any]]:
    """Compile a model ``INSERT`` caching the static SQL template per model shape."""

    from django.db import connections

    from onboarding.pg_writes import _compile_insert

    connection = connections[using]
    cls = type(instance)
    refs = references or {}
    key = (using, type(connection.ops), cls, tuple(refs.items()), source, returning)
    with _INSERT_TEMPLATE_LOCK:
        template = _INSERT_TEMPLATES.get(key)
    if template is None:
        stmt, _initial_params = _compile_insert(
            instance,
            using=using,
            references=references,
            source=source,
            returning=returning,
        )
        value_fields = tuple(
            field
            for field in cls._meta.concrete_fields
            if not field.primary_key and field.attname not in refs
        )
        template = (stmt, value_fields)
        with _INSERT_TEMPLATE_LOCK:
            _INSERT_TEMPLATES[key] = template
    stmt, value_fields = template
    params = [
        field.get_db_prep_save(field.pre_save(instance, add=True), connection=connection)
        for field in value_fields
    ]
    return stmt, params


def _create_signup_in_one_statement(
    request: Any, sociallogin: Any, user: Any, addresses: list[Any]
) -> bool:
    """Brand-new provider sign-up: user, identity, social account, addresses in one CTE.

    The stock path costs a username probe plus four autocommitted ``INSERT``
    round trips on the primary (``User``, its ``post_save`` ``IdentityState``
    row, ``SocialAccount``, the address rows) and the ``post_save`` receivers'
    cache traffic for an account that cannot have any cached state yet.  On
    PostgreSQL this is one data-modifying ``WITH`` (the rows are compiled by
    the ORM, so defaults and adapters are unchanged) followed by the one
    signal that carries meaning for a new account, ``auth.user_created``.

    The username is the opaque random one ``populate_username`` would pick,
    without the existence probe: a collision (36**8 apart) surfaces as the
    unique violation and is retried once with a fresh name.  Returns ``False``
    -- nothing written -- where the statement is unavailable (SQLite), so the
    caller keeps the ORM path.
    """

    from django.db import connections, router
    from django.utils.crypto import get_random_string

    from accounts.session_store import combined_cycle_write
    from accounts_ext.models import IdentityState
    from courses.services.member_home_cache import note_user_created_in_request

    using = router.db_for_write(user.__class__)
    if not combined_cycle_write(using):
        return False
    account = sociallogin.account
    if not getattr(account, "provider", "") or not getattr(account, "uid", ""):
        return False

    generated_username = not user.username
    for attempt in (0, 1):
        if generated_username:
            user.username = get_random_string(8, "abcdefghijklmnopqrstuvwxyz0123456789")
        user.pk = None
        user_sql, user_params = _fast_compile_insert(user, using=using, returning="id")
        ident_sql, ident_params = _fast_compile_insert(
            IdentityState(normalized_email=normalize_account_email(user.email)),
            using=using,
            references={"user_id": "id"},
            source="u_row",
        )
        account.pk = None
        account.user_id = None
        social_sql, social_params = _fast_compile_insert(
            account, using=using, references={"user_id": "id"}, source="u_row", returning="id"
        )
        ctes = [f"u_row AS ({user_sql})", f"new_ident AS ({ident_sql})", f"s_row AS ({social_sql})"]
        params = [*user_params, *ident_params, *social_params]
        for index, address in enumerate(addresses):
            address.pk = None
            address_sql, address_params = _fast_compile_insert(
                address,
                using=using,
                references={"user_id": "id"},
                source="u_row",
                returning="id",
            )
            ctes.append(f"e{index} AS ({address_sql})")
            params.extend(address_params)
        address_ids = " UNION ALL ".join(f"SELECT id FROM e{i}" for i in range(len(addresses)))
        sql = f"WITH {', '.join(ctes)} SELECT (SELECT id FROM u_row), (SELECT id FROM s_row), " + (
            f"ARRAY({address_ids})" if addresses else "ARRAY[]::bigint[]"
        )
        connection = connections[using]
        try:
            # A failed statement poisons an enclosing transaction (tests); in
            # autocommit it is simply refused, with no extra round trips.
            if connection.in_atomic_block:
                with transaction.atomic(using=using), connection.cursor() as cursor:
                    cursor.execute(sql, params)
                    row = cursor.fetchone()
            else:
                with connection.cursor() as cursor:
                    cursor.execute(sql, params)
                    row = cursor.fetchone()
        except IntegrityError as exc:
            if attempt == 0 and generated_username and "username" in str(exc):
                continue
            raise
        break
    user_id, account_id, address_pks = row
    user.pk = user_id
    user._state.adding = False
    user._state.db = using
    account.user = user
    account.pk = account.id = account_id
    account._state.adding = False
    account._state.db = using
    for address, address_pk in zip(addresses, address_pks, strict=True):
        address.pk = address_pk
        address.user = user
        address._state.adding = False
        address._state.db = using
    note_user_created_in_request(user.pk)
    # The ``post_save`` receivers still run (``auth.user_created``, anything a
    # deployment connects), flagged ``raw`` because ``IdentityState`` is already
    # inserted above, and scoped to ``last_login`` so per-user cache invalidators
    # do not push Redis stamp pipelines for a freshly minted pk that cannot hold
    # cached learner or member-home state yet.
    post_save.send(
        sender=type(user),
        instance=user,
        created=True,
        raw=True,
        using=using,
        update_fields=frozenset({"last_login"}),
    )
    return True


class FastEmailVerificationStage(_AllauthEmailVerificationStage):
    """Skip redundant ``EmailAddress`` / ``User`` SELECTs for a fresh password signup."""

    def handle(self):
        from allauth.account import app_settings as account_app_settings
        from allauth.account.adapter import get_adapter as get_account_adapter
        from allauth.account.app_settings import EmailVerificationMethod
        from allauth.account.internal.flows.email_verification import (
            handle_verification_email_rate_limit,
        )
        from allauth.account.models import get_emailconfirmation_model

        login = self.login
        address = (
            getattr(login.user, "_dtc_signup_email_address", None)
            if login.user is not None
            else None
        )
        if address is None or address.verified or address.user_id != login.user.pk:
            return super().handle()
        delattr(login.user, "_dtc_signup_email_address")
        email_verification = login.email_verification
        if email_verification == EmailVerificationMethod.NONE:
            return None, True
        if (
            email_verification == EmailVerificationMethod.OPTIONAL and not login.signup
        ) or account_app_settings.EMAIL_VERIFICATION_BY_CODE_ENABLED:
            return super().handle()
        if handle_verification_email_rate_limit(self.request, address.email):
            address.user = login.user
            confirmation = get_emailconfirmation_model().create(address)
            confirmation.send(self.request, signup=login.signup)
        response = None
        if email_verification == EmailVerificationMethod.MANDATORY:
            response = get_account_adapter().respond_email_verification_sent(
                self.request, login.user
            )
        return response, True


class AccountAdapter(DefaultAccountAdapter):
    """Email + password accounts, open to everyone, mailed through Relay.

    Signup is open in every environment next to the social providers.  A
    signup with an address that already has an account never creates a second
    one and never says so on the page (``ACCOUNT_PREVENT_ENUMERATION``): the
    visitor sees the usual "check your email" page and the address's owner is
    mailed a note pointing at sign-in and password reset.  An unverified
    password account cannot sign in (``ACCOUNT_EMAIL_VERIFICATION =
    "mandatory"``), and the first provider sign-in that proves the address
    takes it over and clears that password (see
    ``ConsolidatingSocialAccountAdapter``), so planting an account on someone
    else's address gains nothing.
    """

    error_messages = {
        **DefaultAccountAdapter.error_messages,
        "email_taken": (
            "An account with this email already exists. Sign in with "
            "Google, GitHub, or Slack, or reset your password."
        ),
    }

    def is_open_for_signup(self, request):
        del request
        return True

    def populate_username(self, request, user):
        """Give a new account a unique opaque username, as imported ones have.

        Members sign in by email (``ACCOUNT_USER_MODEL_USERNAME_FIELD =
        None``), so allauth leaves ``username`` blank, and the model's unique
        ``username`` would refuse the second blank one.
        """

        del request
        if getattr(user, "username", None):
            return
        from django.utils.crypto import get_random_string

        from core.db_router import replica_reads

        alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
        with replica_reads():
            while True:
                candidate = get_random_string(8, alphabet)
                if not User.objects.filter(username=candidate).exists():
                    user.username = candidate
                    return

    def pre_authenticate(self, request, **credentials):
        """Check allauth's failed-login limits without spending cache writes.

        allauth consumes the ``login_failed`` allowance (per IP and per
        address: a cache read and write each) before authenticating, then
        rolls it back (the same again) when the password was right, so every
        successful sign-in cost eight process-cache operations.  Here the
        sign-in only *reads* the allowance in one ``get_many`` round trip,
        which still refuses an exhausted address or IP before the password is
        tried, and :meth:`authentication_failed` spends it, so a failed
        attempt counts exactly as before and a successful one touches the
        cache once for this check instead of twice.
        """

        import time

        from allauth.account import app_settings
        from allauth.core.internal.ratelimit import (
            apply_rate,
            get_cache_key,
            parse_rates,
        )
        from django.core.cache import cache

        self._login_failed_rl_usage = None
        cache_key = self._get_login_attempts_cache_key(request, **credentials)
        rates = parse_rates(app_settings.RATE_LIMITS.get("login_failed"))
        if not rates:
            return
        keys = [
            get_cache_key(request, action="login_failed", rate=rate, key=cache_key)
            for rate in rates
        ]
        # One round trip for both allowances (per IP + per address) instead
        # of one ``cache.get`` each (intake 00087aae).
        histories = cache.get_many(keys)
        now = time.time()
        for key, rate in zip(keys, rates, strict=True):
            history = histories.get(key, [])
            allowed, _ = apply_rate(history, now, rate, dry_run=True)
            if not allowed:
                raise self.validation_error("too_many_login_attempts")

    def authentication_failed(self, request, **credentials):
        from allauth.core import ratelimit

        cache_key = self._get_login_attempts_cache_key(request, **credentials)
        ratelimit.consume(request, action="login_failed", key=cache_key)

    def get_login_stages(self):
        stages = list(super().get_login_stages())
        return [
            "accounts.auth.FastEmailVerificationStage"
            if stage == "allauth.account.stages.EmailVerificationStage"
            else stage
            for stage in stages
        ]

    # allauth queues a flash message on every sign-in and sign-out.  Almost no
    # page here renders queued messages, so they wait in the session until one
    # does -- Account settings' Sign-in methods section -- and that page then
    # greeted members with a stale "Successfully signed in as ...".  The
    # masthead's Account menu already says who is signed in, so these two are
    # never queued.  Messages about a change the member just made (a provider
    # connected or disconnected, a password changed) still are.
    SUPPRESSED_MESSAGE_TEMPLATES = frozenset(
        {
            "account/messages/logged_in.txt",
            "account/messages/logged_out.txt",
        }
    )

    def add_message(
        self,
        request,
        level,
        message_template=None,
        message_context=None,
        extra_tags="",
        message=None,
    ):
        if message_template in self.SUPPRESSED_MESSAGE_TEMPLATES:
            return
        super().add_message(
            request,
            level,
            message_template=message_template,
            message_context=message_context,
            extra_tags=extra_tags,
            message=message,
        )

    def logout(self, request):
        session = getattr(request, "session", None)
        prepare_relogin = getattr(session, "prepare_relogin", None)
        if getattr(request, "_dtc_social_signin", False) and prepare_relogin is not None:
            from django.contrib.auth.models import AnonymousUser
            from django.contrib.auth.signals import user_logged_out

            user = getattr(request, "user", None)
            if not getattr(user, "is_authenticated", False):
                user = None
            user_logged_out.send(
                sender=user.__class__ if user is not None else None,
                request=request,
                user=user,
            )
            prepare_relogin()
            if hasattr(request, "user"):
                request.user = AnonymousUser()
            if hasattr(request, "_cached_user"):
                delattr(request, "_cached_user")
            return
        super().logout(request)

    def post_login(
        self,
        request,
        user,
        *,
        email_verification,
        signal_kwargs,
        email,
        signup,
        redirect_url,
    ):
        """Send new accounts through the welcome profile step where needed."""

        if signup:
            from allauth.account.utils import get_login_redirect_url
            from django.urls import reverse

            from surveys import respondents

            target = get_login_redirect_url(request, redirect_url, signup=True)
            destination = urlsplit(target)
            join_requested = parse_qs(destination.query).get("join") == ["1"]
            slack_join = join_requested and destination.path == reverse("slack")
            # These flows collect profile details before or after their account step.
            survey_claim = respondents.certificate_claim_response(request, target, user=user)
            if (
                target.startswith(reverse("login_popup_done"))
                or destination.fragment == "register"
                or slack_join
                or survey_claim is not None
            ):
                redirect_url = target
            else:
                if target == settings.LOGIN_REDIRECT_URL:
                    # Nothing else is waiting for this new member: after the
                    # profile step they land on /welcome, the community rules
                    # and membership lines (intake 10fa7906).
                    target = reverse("welcome")
                redirect_url = (
                    f"{reverse('account_welcome')}?{urlencode({'next': target, 'onboarding': '1'})}"
                )
        return super().post_login(
            request,
            user,
            email_verification=email_verification,
            signal_kwargs=signal_kwargs,
            email=email,
            signup=signup,
            redirect_url=redirect_url,
        )

    def send_notification_mail(self, template_prefix, user, context=None, email=None):
        if template_prefix not in ACCOUNT_MAIL_PURPOSES:
            # No package mail exists for this notice (e.g. a provider was
            # connected), so ``send_mail`` would drop it; skip the address and
            # provider-app lookups that building its context costs.
            logger.info("account_mail_skipped template=%s", template_prefix)
            return None
        # Imported and one-click accounts often have no ``EmailAddress`` row;
        # the account address is where their notices go.
        if not email and not EmailAddress.objects.filter(user=user, primary=True).exists():
            email = getattr(user, "email", None) or None
        return super().send_notification_mail(template_prefix, user, context, email)

    def send_mail(self, template_prefix: str, email: str, context: dict) -> None:
        import uuid

        from core.db_router import replica_reads
        from course_management.package_mail import mail_idempotency_key

        purpose = ACCOUNT_MAIL_PURPOSES.get(template_prefix)
        if purpose is None:
            # A notice this site has no template for (e.g. a provider was
            # connected).  It was never sent before notifications were on.
            logger.info("account_mail_skipped template=%s", template_prefix)
            return
        user = context.get("user")
        if user is None:
            from accounts.forms import _account_for_email

            with replica_reads():
                user = _account_for_email(email)
        _send_account_package_mail(
            purpose=purpose,
            to=email,
            context=self._mail_context(template_prefix, context),
            idempotency_key=mail_idempotency_key("account", purpose, uuid.uuid4().hex),
            category="account",
            user=user,
            extra=(
                {"reply_to": settings.SITE_CONTACT_EMAIL}
                if purpose == "account-verify-email" and settings.SITE_CONTACT_EMAIL
                else None
            ),
        )
        record_event(
            "auth.account_mail_queued",
            user=user,
            properties={"purpose": purpose},
        )

    def get_email_confirmation_url(self, request, emailconfirmation):
        from allauth.account.utils import get_next_redirect_url

        from accounts.views.verification_sent import resend_destination

        url = super().get_email_confirmation_url(request, emailconfirmation)
        if request is None:
            return url
        next_url = get_next_redirect_url(request) or resend_destination(
            request, emailconfirmation.email_address.email
        )
        if next_url:
            parts = urlsplit(url)
            query = "&".join(filter(None, (parts.query, urlencode({"next": next_url}))))
            return parts._replace(query=query).geturl()
        return url

    def respond_email_verification_sent(self, request, user):
        from allauth.account.utils import get_next_redirect_url

        from accounts.views.verification_sent import remember_verification_sent

        email = ""
        if user is not None and getattr(user, "email", None):
            email = str(user.email).strip()
        elif request is not None:
            email = str(request.POST.get("email") or request.POST.get("login") or "").strip()
        if request is not None and email:
            remember_verification_sent(
                request, email=email, kind="account", next_url=get_next_redirect_url(request) or ""
            )
        return super().respond_email_verification_sent(request, user)

    def _mail_context(self, template_prefix: str, context: dict) -> dict:
        from django.urls import reverse

        site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
        if template_prefix.startswith("account/email/email_confirmation"):
            return {"verify_url": context["activate_url"]}
        if template_prefix == "account/email/password_reset_key":
            return {"reset_url": context["password_reset_url"]}
        if template_prefix == "account/email/account_already_exists":
            return {
                "login_url": f"{site}{reverse('login')}",
                "reset_url": f"{site}{reverse('account_reset_password')}",
            }
        return {
            "password_action": _PASSWORD_ACTIONS[template_prefix],
            "reset_url": f"{site}{reverse('account_reset_password')}",
        }


#: Provider HTTPS timeouts, (connect, read) in seconds.  A provider that does
#: not accept a connection within 2 s is down for this sign-in; the read limit
#: stays at allauth's 5 s default.
PROVIDER_TIMEOUT = (2.0, float(socialaccount_app_settings.REQUESTS_TIMEOUT))

_provider_http_local = threading.local()
_provider_adapter_lock = threading.Lock()
_provider_adapter: HTTPAdapter | None = None
_provider_ssl_context: Any = None


def _shared_provider_ssl_context() -> Any:
    """Process-wide verified ``SSLContext`` loaded once from the CA bundle.

    ``requests.adapters.HTTPAdapter`` otherwise constructs a fresh
    ``SSLContext`` and re-parses ``certifi/cacert.pem`` (~140 PEM certificates)
    whenever a provider TLS socket opens or reconnects.
    """

    global _provider_ssl_context
    if _provider_ssl_context is not None:
        return _provider_ssl_context
    import os as _os

    from requests.adapters import DEFAULT_CA_BUNDLE_PATH
    from urllib3.util.ssl_ import create_urllib3_context

    ctx = create_urllib3_context()
    if DEFAULT_CA_BUNDLE_PATH and _os.path.exists(DEFAULT_CA_BUNDLE_PATH):
        if _os.path.isdir(DEFAULT_CA_BUNDLE_PATH):
            ctx.load_verify_locations(capath=DEFAULT_CA_BUNDLE_PATH)
        else:
            ctx.load_verify_locations(cafile=DEFAULT_CA_BUNDLE_PATH)
    else:
        ctx.load_default_certs()
    _provider_ssl_context = ctx
    return ctx


class _ProviderHTTPAdapter(HTTPAdapter):
    """``HTTPAdapter`` that reuses a pre-loaded CA ``SSLContext`` across sockets."""

    def init_poolmanager(
        self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any
    ) -> None:
        pool_kwargs.setdefault("ssl_context", _shared_provider_ssl_context())
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def cert_verify(self, conn: Any, url: str, verify: Any, cert: Any) -> None:
        if verify is True and not cert and url.lower().startswith("https"):
            conn.cert_reqs = "CERT_REQUIRED"
            conn.ca_certs = None
            conn.ca_cert_dir = None
            return
        super().cert_verify(conn, url, verify, cert)


def _shared_provider_adapter() -> HTTPAdapter:
    """One connection pool per process for provider HTTPS.

    A sign-in reaches a provider about once a minute per process, spread over
    every gunicorn thread.  Per-thread pools were almost always cold by the
    time a thread saw its next sign-in, so each callback paid a fresh TCP and
    TLS handshake per provider host.  urllib3 pools are thread-safe; only the
    pool is shared -- cookies and auth stay on each thread's session.
    """

    global _provider_adapter
    with _provider_adapter_lock:
        if _provider_adapter is None:
            _provider_adapter = _ProviderHTTPAdapter(pool_connections=8, pool_maxsize=16)
        return _provider_adapter


def warm_signin_runtime() -> None:
    """Pre-compile lazy validators and TLS CA trust at app ready (pre-fork)."""

    from django.core.validators import validate_email

    validate_email("warmup@example.com")
    _shared_provider_adapter()


class _PooledProviderSession(requests.Session):
    """Thread-local HTTPS session over the process-wide provider pool that
    keeps TLS connections warm across ``with
    get_adapter().get_requests_session() as sess:`` blocks while clearing
    per-call cookies and auth state on exit."""

    def request(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", PROVIDER_TIMEOUT)
        with signin_phases.timed("provider", exclusive=False):
            return super().request(method, url, *args, **kwargs)

    def __exit__(self, *args: Any) -> None:
        self.cookies.clear()
        self.auth = None


def _get_pooled_provider_session() -> _PooledProviderSession:
    session: _PooledProviderSession | None = getattr(_provider_http_local, "session", None)
    if session is None:
        session = _PooledProviderSession()
        adapter = _shared_provider_adapter()
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _provider_http_local.session = session
    return session


#: The hosts a sign-in callback talks to: Google's token endpoint, GitHub's
#: token endpoint and GitHub's API (profile and addresses).
#:
#: GitHub's API is warmed through ``/rate_limit``, the one endpoint GitHub does
#: not charge against the REST quota.  An anonymous ``HEAD /`` is charged: every
#: worker of every container on the host spent one of the egress IP's 60
#: anonymous requests an hour each round, which exhausted the quota within
#: minutes and failed production content sync with 403 (incident 2026-12-09).
PROVIDER_KEEPWARM_URLS = (
    "https://oauth2.googleapis.com/",
    "https://github.com/",
    "https://api.github.com/rate_limit",
)
#: Connections each round holds open at once, so the shared pool keeps that
#: many: the GitHub callback asks ``/user`` and ``/user/emails`` in parallel
#: (``accounts.github_oauth``) and one warm ``api.github.com`` connection left
#: the second call a fresh TCP and TLS handshake (intake 3ce11420).
PROVIDER_KEEPWARM_CONNECTIONS = {"api.github.com": 2}
#: Seconds between keep-warm rounds, drawn uniformly per round under typical
#: 60 s upstream idle connection timeouts so the pooled TCP+TLS sockets stay
#: warm while workers of both replicas do not fire together.
PROVIDER_KEEPWARM_INTERVAL = (35.0, 50.0)

_keepwarm_lock = threading.Lock()
_keepwarm_thread: threading.Thread | None = None
_keepwarm_stop = threading.Event()


def _keepwarm_session() -> requests.Session:
    session = requests.Session()
    adapter = _shared_provider_adapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def keep_provider_connections_warm(session: requests.Session | None = None) -> int:
    """One keep-warm round: a ``HEAD`` to each provider host through the shared pool.

    A worker process sees a sign-in only every few minutes, longer than the
    providers keep an idle connection open, so most callbacks paid a fresh TCP
    and TLS handshake before the token exchange (intake f4482c77).  A ``HEAD``
    every 60-90 s keeps connections open in the process-wide pool that the
    callbacks use.  It carries no credentials and nothing about any
    member.  Every failure is swallowed: an unreachable provider costs this
    background thread at most the timeouts and never touches a request.
    Returns how many hosts answered.
    """

    session = session or _keepwarm_session()
    answered = 0
    for url in PROVIDER_KEEPWARM_URLS:
        held: list[requests.Response] = []
        try:
            host = urlsplit(url).hostname or ""
            for _connection in range(PROVIDER_KEEPWARM_CONNECTIONS.get(host, 1)):
                # ``stream=True`` keeps the connection checked out until it is
                # closed, so the next ``HEAD`` opens (or reuses) another one.
                held.append(
                    session.head(url, timeout=PROVIDER_TIMEOUT, allow_redirects=False, stream=True)
                )
            # Consume the empty HEAD bodies after all connections are checked
            # out. Closing an unread response closes its socket in urllib3.
            for response in held:
                _ = response.content
            answered += 1
        except Exception as error:
            logger.debug(
                "provider_keepwarm_failed host=%s exception_type=%s",
                urlsplit(url).hostname,
                type(error).__name__,
            )
        finally:
            for response in held:
                response.close()
    return answered


def _keepwarm_loop() -> None:
    session = _keepwarm_session()
    try:
        keep_provider_connections_warm(session)
    except Exception:
        logger.debug("provider_keepwarm_round_failed", exc_info=True)
    while not _keepwarm_stop.wait(random.uniform(*PROVIDER_KEEPWARM_INTERVAL)):  # nosec B311
        try:
            keep_provider_connections_warm(session)
        except Exception:  # Never let the thread die on an unexpected error.
            logger.debug("provider_keepwarm_round_failed", exc_info=True)


def start_provider_keepwarm() -> bool:
    """Start this process's keep-warm thread once; ``False`` when off or running.

    Called from Gunicorn's ``post_worker_init`` so every worker process keeps
    its own pool warm.  Off unless ``SOCIAL_PROVIDER_KEEPWARM`` is set
    (production turns it on), so tests and management commands never reach
    the providers.
    """

    global _keepwarm_thread
    if not getattr(settings, "SOCIAL_PROVIDER_KEEPWARM", False):
        return False
    with _keepwarm_lock:
        if _keepwarm_thread is not None and _keepwarm_thread.is_alive():
            return False
        _keepwarm_stop.clear()
        _keepwarm_thread = threading.Thread(
            target=_keepwarm_loop, name="provider-keepwarm", daemon=True
        )
        _keepwarm_thread.start()
    try:
        from course_management.observability.events import event_schema_version

        ConsolidatingSocialAccountAdapter()._db_apps_for_site(HttpRequest())
        event_schema_version()
    except Exception:
        logger.debug("provider_keepwarm_cache_warm_failed", exc_info=True)
    return True


def stop_provider_keepwarm() -> None:
    """Stop the keep-warm thread (tests)."""

    global _keepwarm_thread
    with _keepwarm_lock:
        thread = _keepwarm_thread
        _keepwarm_thread = None
    _keepwarm_stop.set()
    if thread is not None:
        thread.join(timeout=5)


#: Per-process ``SocialApp`` lookups, keyed by (site, provider, client id) and
#: site-wide DB app tuples.  An app changes only when an operator edits it; a
#: save, delete or site change in this process clears the cache at once
#: (``core.ttl_cache`` write hooks and ``invalidate_social_app_cache``).  A 24 h
#: TTL outlives low-frequency OAuth callbacks across multi-worker Gunicorn pools
#: so callbacks do not re-query ``socialaccount_socialapp`` every 5 minutes.
_social_app_cache: MonotonicTTLCache[tuple[Any, ...], Any] = MonotonicTTLCache(
    ttl_seconds=86400.0,
    invalidated_by_labels=frozenset(
        {"socialaccount.socialapp", "socialaccount.socialapp_sites", "sites.site"}
    ),
)


def invalidate_social_app_cache(sender: Any = None, **kwargs: Any) -> None:
    """``m2m_changed`` receiver for ``SocialApp.sites``: adding or removing a
    site writes the through table without a ``post_save``."""

    del sender, kwargs
    _social_app_cache.clear()


#: How often a returning social sign-in refreshes ``User.last_login``.
LAST_LOGIN_REFRESH = timedelta(hours=1)

#: ID-token claims that differ on every sign-in (issue/expiry times, token
#: hashes, the nonce).  They say nothing about the member, so a sign-in whose
#: other provider data is unchanged does not rewrite the stored row for them.
#: GitHub's profile also carries counts and timestamps that move without the
#: member doing anything (someone follows them, they push to an unrelated
#: repo): ``followers``, ``following``, the repo/gist counts and ``updated_at``
#: would otherwise rewrite the stored row on nearly every GitHub sign-in and
#: turn that rewrite into the callback's first primary write.
VOLATILE_EXTRA_DATA_KEYS = frozenset(
    {
        "iat",
        "exp",
        "nbf",
        "at_hash",
        "c_hash",
        "nonce",
        "auth_time",
        "jti",
        "sid",
        "session_state",
        "followers",
        "following",
        "public_repos",
        "public_gists",
        "private_gists",
        "total_private_repos",
        "owned_private_repos",
        "disk_usage",
        "collaborators",
        "plan",
        "two_factor_authentication",
        "updated_at",
    }
)


def _stable_extra_data(data: object) -> object:
    if isinstance(data, dict):
        return {key: value for key, value in data.items() if key not in VOLATILE_EXTRA_DATA_KEYS}
    return data


def lookup_socialaccount_with_conflict(provider: str, uid: str) -> SocialAccount | None:
    """Load ``(provider, uid)`` with its user, identity state, and conflict flag on standby."""

    from core.db_router import replica_reads

    sibling_account = SocialAccount.objects.filter(
        provider=OuterRef("provider"),
        user_id=OuterRef("user_id"),
    ).exclude(uid=OuterRef("uid"))
    with replica_reads():
        try:
            return (
                SocialAccount.objects.select_related("user", "user__identity")
                .annotate(_dtc_has_provider_uid_conflict=Exists(sibling_account))
                .get(provider=provider, uid=uid)
            )
        except SocialAccount.DoesNotExist:
            return None


def _prepare_looked_up_token(sociallogin: SocialLogin, account: SocialAccount) -> None:
    """Compare incoming ``SocialToken`` on standby before writes; defer any write."""

    if not socialaccount_app_settings.STORE_TOKENS or not sociallogin.token:
        return
    from allauth.socialaccount.models import SocialToken

    from core.db_router import replica_reads

    incoming = sociallogin.token
    app = incoming.app
    if app and not app.pk:
        app = None
    with replica_reads():
        existing = SocialToken.objects.filter(account=account, app=app).first()
    if existing is None:
        sociallogin._dtc_token_plan = ("create", incoming, app)  # type: ignore[attr-defined]
        return
    update_fields: list[str] = []
    if existing.token != incoming.token:
        existing.token = incoming.token
        update_fields.append("token")
    if incoming.token_secret and existing.token_secret != incoming.token_secret:
        existing.token_secret = incoming.token_secret
        update_fields.append("token_secret")
    if existing.expires_at != incoming.expires_at:
        existing.expires_at = incoming.expires_at
        update_fields.append("expires_at")
    sociallogin.token = existing
    if update_fields:
        sociallogin._dtc_token_plan = ("update", existing, update_fields)  # type: ignore[attr-defined]
    else:
        sociallogin._dtc_token_plan = None  # type: ignore[attr-defined]


def _persist_looked_up_token(sociallogin: SocialLogin) -> None:
    """Persist a new or changed ``SocialToken`` after existing-connection validation."""

    plan = getattr(sociallogin, "_dtc_token_plan", None)
    if plan is None:
        return
    sociallogin._dtc_token_plan = None  # type: ignore[attr-defined]
    kind = plan[0]
    if kind == "update":
        existing, update_fields = plan[1], plan[2]
        existing.save(update_fields=update_fields)
        return
    from allauth.socialaccount.models import SocialToken

    incoming, app = plan[1], plan[2]
    incoming.account = sociallogin.account
    incoming.app = app
    try:
        incoming.save()
    except IntegrityError:
        existing = SocialToken.objects.get(account=sociallogin.account, app=app)
        update_fields = []
        if existing.token != incoming.token:
            existing.token = incoming.token
            update_fields.append("token")
        if incoming.token_secret and existing.token_secret != incoming.token_secret:
            existing.token_secret = incoming.token_secret
            update_fields.append("token_secret")
        if existing.expires_at != incoming.expires_at:
            existing.expires_at = incoming.expires_at
            update_fields.append("expires_at")
        if update_fields:
            existing.save(update_fields=update_fields)
        sociallogin.token = existing


def _lookup_by_socialaccount(self: SocialLogin) -> bool:
    """``SocialLogin._lookup_by_socialaccount`` with one standby read and no write.

    allauth reads the social account, then its user in a second query, and
    rewrites the account row on every sign-in.  That ``UPDATE`` was the
    callback's first write, so every later read -- the identity state and
    the provider-uid conflict check included -- went to the remote primary
    (intake f4482c77).  Here the account, its user and the user's identity
    state come in one joined read, and the row (and any changed ``SocialToken``)
    is written later, by ``_save_looked_up_account`` after the identity checks
    passed, and only when the data actually changed.  No result is cached
    across requests: every sign-in reads the identity state afresh.
    """

    assert not self.is_existing  # nosec
    key = (self.account.provider, self.account.uid)
    if getattr(self, "_dtc_preloaded_socialaccount_miss", None) == key:
        return False
    preloaded = getattr(self, "_dtc_preloaded_socialaccount", None)
    if preloaded is not None and (preloaded.provider, preloaded.uid) == key:
        account = preloaded
    else:
        loaded = lookup_socialaccount_with_conflict(self.account.provider, self.account.uid)
        if loaded is None:
            return False
        account = loaded
    incoming = self.account.extra_data
    changed = _stable_extra_data(account.extra_data) != _stable_extra_data(incoming)
    account.extra_data = incoming
    self.account = account
    self.user = account.user
    # Read in this request, so ``is_existing`` need not ask again.
    self._dtc_loaded_user_pk = account.user.pk  # type: ignore[attr-defined]
    self._dtc_account_changed = changed  # type: ignore[attr-defined]
    _prepare_looked_up_token(self, account)
    return True


_allauth_is_existing = SocialLogin.is_existing


def _is_existing(self: SocialLogin) -> bool:
    """allauth's ``is_existing`` without the ``EXISTS`` for a user this request read.

    allauth asks twice per callback whether the user row exists.  A user that
    ``_lookup_by_socialaccount`` just read is known to exist; any other user
    (a signup, a survivor swapped in by identity resolution) is still asked.
    """

    user = self.user
    pk = getattr(user, "pk", None)
    if pk is not None and pk == getattr(self, "_dtc_loaded_user_pk", None):
        return True
    return bool(_allauth_is_existing.fget(self))  # type: ignore[attr-defined]


def _save_looked_up_account(request: HttpRequest | None, sociallogin: SocialLogin) -> None:
    """Write the social account/token rows deferred by ``_lookup_by_socialaccount``."""

    if not hasattr(sociallogin, "_dtc_account_changed"):
        return
    if sociallogin._dtc_account_changed:
        # ``last_login`` is ``auto_now``: the save stamps it.
        sociallogin.account.save(update_fields=["extra_data", "last_login"])
        sociallogin._dtc_account_changed = False
    _persist_looked_up_token(sociallogin)
    socialaccount_signals.social_account_updated.send(
        sender=SocialLogin, request=request, sociallogin=sociallogin
    )


_allauth_process_auto_signup_email: Any = None


def _process_auto_signup_email(request: HttpRequest, sociallogin: SocialLogin) -> tuple[bool, Any]:
    """Skip allauth's redundant ``assess_unique_email`` on already-cleared sign-ups.

    ``ConsolidatingSocialAccountAdapter.pre_social_login`` already proved on
    the standby that no account or ``EmailAddress`` holds any address in
    ``_dtc_unclaimed_emails`` (using indexed ``UPPER(email)`` lookups).
    allauth's stock ``assess_unique_email`` would re-query ``EmailAddress``
    and ``accounts_user`` with an unindexed ``email = %s`` sequential scan.
    """

    unclaimed = getattr(sociallogin, "_dtc_unclaimed_emails", None)
    if unclaimed and sociallogin.email_addresses:
        email = sociallogin.email_addresses[0].email
        if email and email.lower() in unclaimed:
            return True, None
    return _allauth_process_auto_signup_email(request, sociallogin)


def install_social_login_lookup() -> None:
    """Swap in the single-read lookup (``AccountsConfig.ready``); idempotent."""

    from allauth.socialaccount.internal.flows import signup as social_signup_flows

    global _allauth_process_auto_signup_email
    if social_signup_flows.process_auto_signup_email is not _process_auto_signup_email:
        _allauth_process_auto_signup_email = social_signup_flows.process_auto_signup_email
        social_signup_flows.process_auto_signup_email = _process_auto_signup_email

    SocialLogin._lookup_by_socialaccount = _lookup_by_socialaccount  # type: ignore[method-assign]
    SocialLogin.is_existing = property(_is_existing)  # type: ignore[method-assign,assignment]


def _mark_social_signin(request: HttpRequest | None) -> None:
    if request is not None:
        request._dtc_social_signin = True  # type: ignore[attr-defined]


def update_last_login(
    sender: Any, user: Any, request: HttpRequest | None = None, **kwargs: Any
) -> None:
    import os as _os

    if _os.getenv("DTC_DEBUG_UL2"):
        print(f"DEBUG_UL2 user={getattr(user, 'pk', None)}")
    """Django's ``update_last_login``, at most hourly for a social sign-in.

    Replaces the stock ``user_logged_in`` receiver (same ``dispatch_uid``).  A
    provider sign-in whose ``last_login`` is under an hour old skips the
    ``UPDATE`` on the primary; every other login -- password, a first sign-in
    (``last_login`` empty), a social sign-in after an hour -- writes it exactly
    as before.
    """

    if getattr(user, "_dtc_last_login_written", False):
        # Just inserted in this request with ``last_login`` already populated
        # (e.g. onboarding confirm creating and immediately signing in a new
        # account): avoid a redundant UPDATE on ``accounts_user`` right after
        # the INSERT.
        delattr(user, "_dtc_last_login_written")
        return
    session = getattr(request, "session", None)
    if session is not None and getattr(user, "pk", None) is not None:
        # First link stashed its other-session revocation on the user (no
        # standby SELECT first); it rides in the same session write, no extra
        # primary statement, even when ``last_login`` is still fresh.
        flush_user_id = getattr(user, "_dtc_deferred_flush_user_id", None)
        if flush_user_id == getattr(user, "pk", None):
            flush_defer = getattr(session, "defer_flush_other_sessions", None)
            if flush_defer is not None and flush_defer(flush_user_id):
                try:
                    delattr(user, "_dtc_deferred_flush_user_id")
                except AttributeError:
                    pass
        # The link_succeeded trail rides with the session for the same reason.
        deferred_audit = getattr(user, "_dtc_deferred_audit", None)
        if isinstance(deferred_audit, dict):
            audit_defer = getattr(session, "defer_audit_event", None)
            if audit_defer is not None and audit_defer(**deferred_audit):
                try:
                    delattr(user, "_dtc_deferred_audit")
                except AttributeError:
                    pass
    last_login = getattr(user, "last_login", None)
    if (
        getattr(request, "_dtc_social_signin", False)
        and last_login is not None
        and timezone.now() - last_login < LAST_LOGIN_REFRESH
    ):
        return
    # ``login()`` has just cycled the session key in memory: the stamp rides
    # in the session's own write at the response (accounts.session_store,
    # intake 921b7eb3) instead of its own UPDATE now.
    defer = getattr(session, "defer_last_login", None)
    if defer is not None and getattr(user, "pk", None) is not None:
        user.last_login = timezone.now()
        if defer(user):
            return
    django_update_last_login(sender, user, **kwargs)


class ConsolidatingSocialAccountAdapter(DefaultSocialAccountAdapter):
    """Social sign-in open; a matching identity resolves before this even runs.

    ``is_open_for_signup`` only governs whether allauth may create a brand
    new ``User`` for a social login it found no existing match for.  A social
    login that DOES match an existing member never reaches that decision:
    ``pre_social_login`` below runs first in allauth's pipeline and, on a
    genuinely provider-verified email match, resolves and connects the
    sociallogin to that member's real account (with the quarantine, address,
    and provider-conflict checks already in ``pre_social_login``) — allauth
    then treats it as an existing-user login, never as a signup.  So this
    flag only ever decides the fate of a person with no matching account at
    all, i.e. a genuinely new member, which is the case this site wants to
    let through.
    """

    def get_requests_session(self):
        return _get_pooled_provider_session()

    def _db_apps_for_site(self, request) -> tuple[SocialApp, ...]:
        from core.db_router import replica_reads

        has_request = request is not None
        site_id = getattr(settings, "SITE_ID", None) if has_request else None
        cache_key = ("db_apps", has_request, site_id)
        if has_request and site_id is None:
            with replica_reads():
                return tuple(SocialApp.objects.on_site(request))
        if _social_app_cache.holds(cache_key):
            return _social_app_cache.get_or_compute(cache_key, tuple)
        with replica_reads():
            qs = (
                SocialApp.objects.filter(sites__id=site_id)
                if has_request
                else SocialApp.objects.all()
            )
            rows = tuple(qs)
        if rows:
            _social_app_cache.get_or_compute(cache_key, lambda: rows)
        return rows

    def list_apps(self, request, provider=None, client_id=None):
        from allauth.socialaccount.adapter import _build_apps_from_settings

        provider_to_apps: dict[str, list[SocialApp]] = {}
        for app in self._db_apps_for_site(request):
            if provider and app.provider != provider and app.provider_id != provider:
                continue
            if client_id and app.client_id != client_id:
                continue
            provider_to_apps.setdefault(app.provider, []).append(app)
        settings_apps = _build_apps_from_settings(provider=provider, client_id=client_id)
        for key, configured in settings_apps.items():
            provider_to_apps.setdefault(key, []).extend(configured)
        apps: list[SocialApp] = []
        for provider_apps in provider_to_apps.values():
            apps.extend(provider_apps)
        return apps

    def get_app(self, request, provider, client_id=None):
        # allauth resolves the same app more than once per callback (the
        # provider lookup and the OAuth client each ask), and every sign-in
        # start and callback asks again.  The app is configuration, not
        # member data: cache it per process (``_social_app_cache``), cleared
        # on any write to apps or sites, and read on standby without a separate
        # ``django_site`` lookup.  A missing app is never cached.
        site_id = getattr(settings, "SITE_ID", None) if request is not None else None
        if request is not None and site_id is None:
            try:
                return super().get_app(request, provider, client_id=client_id)
            except SocialApp.DoesNotExist as exc:
                raise Http404("Sign-in provider is unavailable") from exc
        try:
            return _social_app_cache.get_or_compute(
                (request is not None, site_id, provider, client_id),
                lambda: super(ConsolidatingSocialAccountAdapter, self).get_app(
                    request, provider, client_id=client_id
                ),
            )
        except SocialApp.DoesNotExist as exc:
            # An installed provider is not necessarily enabled for this site.
            # Direct login/callback links must fail as an unavailable route.
            raise Http404("Sign-in provider is unavailable") from exc

    def is_open_for_signup(self, request, sociallogin):
        del request, sociallogin
        return True

    def save_user(self, request, sociallogin, form=None):
        """allauth's provider sign-up write in fewer primary statements (intake 921b7eb3).

        Same rows as ``DefaultSocialAccountAdapter.save_user`` with
        ``SocialLogin.save``: the user (its ``post_save`` receivers create
        the identity row and record ``auth.user_created``), the social
        account, its token when tokens are stored, and the addresses
        ``setup_user_email`` keeps -- deduplicated, one primary, and none an
        account already holds.  What changes is the cost:

        - an address ``pre_social_login`` just found unclaimed by any account
          is not looked up again; any other address (an unverified GitHub
          one) is looked up once for all, before the first write, so on the
          standby -- allauth asked per address, on the primary, plus an
          ``EXISTS`` for the brand-new user;
        - the addresses are one multi-row ``INSERT``;
        - ``last_login`` rides in the user ``INSERT`` instead of the login's
          own ``UPDATE`` a few milliseconds later.

        A sign-up through allauth's form (``form`` given) keeps the stock path.
        """

        if form is not None:
            return super().save_user(request, sociallogin, form=form)
        from allauth.account.adapter import get_adapter as get_account_adapter
        from allauth.account.utils import user_email

        user = sociallogin.user
        user.set_unusable_password()
        account_adapter = get_account_adapter()
        addresses, primary = _signup_email_addresses(
            request,
            user,
            sociallogin.email_addresses,
            unclaimed=getattr(sociallogin, "_dtc_unclaimed_emails", frozenset()),
        )
        if user.last_login is None:
            user.last_login = timezone.now()
        if not user.preferred_timezone:
            # The browser's zone, written when the visitor pressed the
            # provider button (``timezone_preference.js``): stored here, the
            # first page after sign-up has no timezone to POST.
            user.preferred_timezone = browser_timezone_name(request) if request else ""
        phone_pending = bool(sociallogin.phone and account_adapter._has_phone_impl)
        stores_token = bool(socialaccount_app_settings.STORE_TOKENS and sociallogin.token)
        if (
            not stores_token
            and not phone_pending
            and _create_signup_in_one_statement(request, sociallogin, user, addresses)
        ):
            pass
        else:
            account_adapter.populate_username(request, user)
            user.save()
            sociallogin.account.user = user
            sociallogin.account.save()
            if stores_token:
                sociallogin.token.account = sociallogin.account
                sociallogin.token.save()
            for address in addresses:
                address.user = user
            if addresses:
                EmailAddress.objects.bulk_create(addresses)
        EmailAddress.objects.fill_cache_for_user(user, addresses)
        if primary and (user_email(user) or "").lower() != primary.email.lower():
            # As ``setup_user_email``: the account email follows the primary
            # address in memory; the row keeps what the provider sent.
            user_email(user, primary.email)
        if sociallogin.phone and account_adapter._has_phone_impl:
            account_adapter.set_phone(user, sociallogin.phone, sociallogin.phone_verified)
        return user

    def is_email_verified(self, provider, email) -> bool:
        """This site never assumes an address is verified.  The provider says.

        allauth calls this from ``Provider.cleanup_email_addresses`` and, when
        it answers ``True``, overwrites the provider's own ``verified`` flag on
        every address before any of the code below runs — including addresses
        GitHub reports as ``verified: false`` and the public profile address,
        which anyone may set to anyone else's.  It answers ``True`` whenever a
        ``VERIFIED_EMAIL`` entry exists in ``SOCIALACCOUNT_PROVIDERS`` or a
        ``verified_email`` key is stored on the ``SocialApp`` row, so leaving
        the base implementation in place would make the linking rule below
        revertible by configuration.

        Roughly 20,000 imported accounts are matched to their enrollments,
        submissions, scores and certificates by email address, and the
        provider's assertion is the only evidence that an address belongs to
        the person presenting it.  Refusing here closes that door structurally
        rather than by settings hygiene.
        """

        del provider, email
        return False

    def pre_social_login(self, request, sociallogin):
        from course_management.observability.events import event_schema_version

        _mark_social_signin(request)
        event_schema_version()
        if sociallogin.is_existing:
            self._validate_existing_connection(request, sociallogin)
            return

        emails = verified_social_emails(sociallogin.email_addresses)
        if not emails:
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="verified_email_required",
            )

        account = getattr(sociallogin, "account", None)
        provider_name = getattr(account, "provider", "") or ""
        uid_value = getattr(account, "uid", "") or ""
        preloaded_candidates = getattr(sociallogin, "_dtc_preloaded_candidates", None)
        if (
            isinstance(preloaded_candidates, tuple)
            and len(preloaded_candidates) == 6
            and preloaded_candidates[:3] == (emails, provider_name, uid_value)
        ):
            candidates_by_id, matched_email_by_id, any_claim = preloaded_candidates[3:]
        else:
            candidates_by_id, matched_email_by_id, any_claim = _candidate_users_and_claim(
                emails,
                provider=provider_name,
                uid=uid_value,
            )
        candidate_ids = tuple(sorted(candidates_by_id))
        if not candidate_ids:
            # An address some account claims without proof (an unverified
            # password account) must not be taken over or duplicated.
            # (Answered by the candidate statement itself: no second read.)
            if any_claim:
                _deny_link(
                    request=request,
                    sociallogin=sociallogin,
                    reason="verified_owner_missing",
                )
            # A provider-verified address no account claims at all is a
            # genuinely new person: let allauth sign them up.  ``save_user``
            # need not ask again for the addresses this check just cleared.
            sociallogin._dtc_unclaimed_emails = frozenset(  # type: ignore[attr-defined]
                email.lower() for email in emails
            )
            return
        if len(candidate_ids) != 1:
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="verified_owner_ambiguous",
                user_ids=candidate_ids,
            )

        user = candidates_by_id[candidate_ids[0]]
        resolved_user = resolve_durable_user(user)
        if resolved_user is None or not resolved_user.is_active:
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="verified_owner_unavailable",
                user_ids=candidate_ids,
            )
        if identity_state_of(resolved_user) == IdentityState.States.QUARANTINED:
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="verified_owner_quarantined",
                user_ids=(resolved_user.pk,),
            )

        if _is_privileged_user(resolved_user) and not _is_signed_in_connect(
            request, sociallogin, resolved_user
        ):
            # A provider address alone never signs anyone into a staff or
            # superuser account (CMP ced137a).  The owner connects the
            # provider from account settings while signed in instead.
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="verified_owner_privileged",
                user_ids=(resolved_user.pk,),
            )

        # The address that selected this account, not whichever sorted first.
        # A GitHub account routinely carries a work and a personal verified
        # address; only one of them is known here, and it is the one that must
        # be written onto the account.  Requiring *every* provider address to
        # be this account's address instead locked out every member with more
        # than one verified address at their provider.
        verified_email = matched_email_by_id[candidate_ids[0]]
        if _account_email(resolved_user) != verified_email:
            # Reached when an alias resolved to a survivor that does not hold
            # the matched address.  Fail closed rather than move a survivor's
            # identity onto an absorbed account's address.
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="verified_owner_claim_mismatch",
                user_ids=(resolved_user.pk,),
            )
        if _provider_uid_conflicts(sociallogin, resolved_user):
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="provider_uid_conflict",
                user_ids=(resolved_user.pk,),
            )

        linked = False

        # Pre-write reads, on the standby (the callback reads the standby
        # until its first write): whether this account is an unclaimed
        # password signup.  The other-sessions revocation rides in the
        # session's own write (no standby SELECT first); a race that slips
        # between these reads and the guarded updates fails closed through
        # the re-read state check and the conditional unique constraint.
        #
        # ``_has_unresolved_email_collision`` is skipped here: with a single
        # candidate the lookup above already proved no other account holds
        # this address via the same indexed branches (verified address,
        # normalized key, UPPER(email)), and a race that slips between that
        # lookup and the guarded updates still fails closed through the
        # compare-and-swap WHERE clauses and
        # ``accounts_active_normalized_email_unique``, surfacing as the same
        # 409 via the IntegrityError path below.
        unclaimed_password_signup = _is_unclaimed_password_signup(resolved_user)

        # Fast path: the common first link (imported member, unusable
        # password, no token storage) writes Identity, User and SocialAccount
        # in one autocommitted data-modifying CTE -- one primary statement,
        # no BEGIN -- instead of a transaction with three writes.  The same
        # CAS WHERE clauses and unique constraints fail closed, so the 409
        # contract is unchanged; rare shapes (password takeover, token
        # storage) and non-PostgreSQL (tests, SQLite has no data-modifying
        # CTEs) keep the old transaction path below.  The fast path needs no
        # stale-session SELECT: the revocation rides in the session's own
        # write (deferred via update_last_login); only the fallback below
        # reads the stale keys.
        if unclaimed_password_signup is False and not socialaccount_app_settings.STORE_TOKENS:
            try:
                fast_resolved = _activate_first_link_in_one_statement(
                    request,
                    sociallogin,
                    resolved_user,
                    verified_email,
                    browser_timezone_name(request) if request else "",
                )
            except IntegrityError:
                # CAS guards (0 rows) or a concurrent unique insert: same 409
                # as the transaction path's IntegrityError below (linked is
                # still False, so not re-raised).
                _deny_link(
                    request=request,
                    sociallogin=sociallogin,
                    reason="normalized_email_conflict",
                    user_ids=(resolved_user.pk,),
                )
            if fast_resolved is not None:
                resolved_user = fast_resolved
                provider = _provider_key(sociallogin)
                # The success trail rides in the session's own write at the
                # response (accounts.session_store, one statement on PostgreSQL)
                # instead of its own primary INSERT now.
                resolved_user._dtc_deferred_audit = _link_succeeded_audit_fields(  # type: ignore[attr-defined]
                    user_id=resolved_user.pk, provider=provider
                )
                record_event(
                    "auth.returning_login",
                    user=resolved_user,
                    properties={
                        "provider": provider,
                        "account_created": False,
                    },
                )
                return
            # Non-PostgreSQL (tests, SQLite): fall through to the transaction
            # path below (BEGIN + 3 writes, 1 commit, asserted by
            # test_first_link..._in_one_transaction).

        # Fallback only (the fast path returned above): the immediate flush
        # needs the stale keys; on PostgreSQL this line never runs.
        stale_session_keys = _stale_user_session_keys(request, resolved_user)

        def link(current: Any, unclaimed_password_signup: bool) -> None:
            nonlocal linked
            linked = True
            _claim_unverified_password_signup(
                current, verified_email, unclaimed=unclaimed_password_signup
            )
            _connect_social_account(request, sociallogin, current)
            _flush_other_user_sessions(request, current, stale_keys=stale_session_keys)

        try:
            resolved_user = _activate_verified_identity(
                resolved_user,
                verified_email,
                link=link,
                stamp_login=False,
                browser_timezone=browser_timezone_name(request) if request else "",
                unclaimed_password_signup=unclaimed_password_signup,
                preloaded=True,
            )
        except IntegrityError:
            if linked:
                # The guards passed; a failure while linking is not an
                # address conflict and is not reported as one.
                raise
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="normalized_email_conflict",
                user_ids=(resolved_user.pk,),
            )
        provider = _provider_key(sociallogin)
        # The success trail rides in the session's own write at the response
        # (accounts.session_store, one statement on PostgreSQL) instead of
        # its own primary INSERT now.
        resolved_user._dtc_deferred_audit = _link_succeeded_audit_fields(  # type: ignore[attr-defined]
            user_id=resolved_user.pk, provider=provider
        )
        record_event(
            "auth.returning_login",
            user=resolved_user,
            properties={
                "provider": provider,
                "account_created": False,
            },
        )

    def _validate_existing_connection(self, request, sociallogin):
        user = resolve_durable_user(sociallogin.user)
        if user is None or not user.is_active:
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="existing_connection_unavailable",
            )
        if identity_state_of(user) == IdentityState.States.QUARANTINED:
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="existing_connection_quarantined",
                user_ids=(user.pk,),
            )
        if _provider_uid_conflicts(sociallogin, user):
            _deny_link(
                request=request,
                sociallogin=sociallogin,
                reason="provider_uid_conflict",
                user_ids=(user.pk,),
            )
        # The checks above read the state committed before this request; the
        # account row is written only after they passed.
        _save_looked_up_account(request, sociallogin)
        sociallogin.user = user
        sociallogin._dtc_loaded_user_pk = user.pk  # type: ignore[attr-defined]


def _bearer_error_response(error) -> JsonResponse:
    # The compatibility API keeps its flat error envelope; 401 stays a generic
    # invalid-token body with no reflected header or credential material.
    body = {"error": error.message} if error.status == 429 else {"error": "Invalid token"}
    response = JsonResponse(body, status=error.status)
    for name, value in error.headers.items():
        response[name] = value
    return response


def _run_with_management_credential(view, request, *args, **kwargs):
    # BE-02: `Bearer` tokens are scoped, expiring, revocable management
    # credentials (`management_auth.APICredential`).  The import is local
    # because `management_api.authentication` imports `accounts` modules.
    from management_api.authentication import (
        APIError,
        mark_used,
    )
    from management_api.authentication import (
        authenticate as authenticate_management_credential,
    )

    try:
        identity = authenticate_management_credential(
            request,
            reject_alternate_sources=False,
        )
    except APIError as error:
        record_event(
            "api.auth_failed",
            request=request,
            properties={"reason": "invalid_management_credential"},
        )
        return _bearer_error_response(error)
    # Staff authority is decided later from this identity (api.safety), never
    # from the linked user's is_staff flag alone.
    request.management_identity = identity  # type: ignore[attr-defined]
    principal = identity.principal
    if principal.kind == principal.Kind.HUMAN and principal.user is not None:
        request.user = principal.user
    mark_used(identity)
    return view(request, *args, **kwargs)


def token_required(view):
    @wraps(view)
    def decorated(request, *args, **kwargs):
        token_key = request.headers.get("Authorization")
        if token_key is not None and token_key.startswith("Bearer "):
            return _run_with_management_credential(view, request, *args, **kwargs)
        if token_key:
            token_key = token_key.replace("Token ", "", 1)
            try:
                token = Token.objects.select_related("user").get(key=token_key)
                user = resolve_durable_user(token.user)
                # Identity-state eligibility rides along with the is_active
                # check: a quarantined account loses token access too, and the
                # denial is the same generic invalid-token response (BE-08).
                if user is None or not user.is_active or not identity_state_eligible(user):
                    raise Token.DoesNotExist
                request.user = user
            except Token.DoesNotExist:
                record_event(
                    "api.auth_failed",
                    request=request,
                    properties={"reason": "invalid_token"},
                )
                return JsonResponse({"error": "Invalid token"}, status=401)
        else:
            record_event(
                "api.auth_failed",
                request=request,
                properties={"reason": "missing_token"},
            )
            return JsonResponse(
                {"error": "Authentication token required"},
                status=401,
            )

        return view(request, *args, **kwargs)

    # The API views introspect this marker; the narrow ignore is the
    # reviewed exemption for setting an attribute on a plain function.
    decorated.requires_token_auth = True  # type: ignore[attr-defined]
    return decorated


def user_display(user) -> str:
    """How allauth names a member in its messages: the address, never the
    opaque generated username."""

    return getattr(user, "email", "") or "your account"


def _b64url_decode_json_object(segment: str) -> dict[str, Any]:
    if not segment:
        raise OAuth2Error("Invalid id_token")
    padding = "=" * ((-len(segment)) % 4)
    try:
        raw = base64.urlsafe_b64decode((segment + padding).encode("ascii"))
        parsed = json.loads(raw)
    except (UnicodeEncodeError, binascii.Error, ValueError, RecursionError) as exc:
        raise OAuth2Error("Invalid id_token") from exc
    if not isinstance(parsed, dict):
        raise OAuth2Error("Invalid id_token")
    return parsed


def _parse_int_claim(payload: dict[str, Any], claim: str) -> int:
    raw = payload[claim]
    if isinstance(raw, bool):
        raise OAuth2Error("Invalid id_token")
    try:
        return int(raw)
    except (ValueError, TypeError, OverflowError) as exc:
        raise OAuth2Error("Invalid id_token") from exc


def _configured_google_issuer(default_issuer: str) -> str | Container[str]:
    providers = getattr(settings, "SOCIALACCOUNT_PROVIDERS", None)
    if isinstance(providers, dict):
        google_cfg = providers.get("google")
        if isinstance(google_cfg, dict) and "ID_TOKEN_ISSUER" in google_cfg:
            return google_cfg["ID_TOKEN_ISSUER"]
    return default_issuer


def _decode_direct_tls_id_token(
    app: Any,
    credential: str | bytes,
    *,
    default_issuer: str = google_views.ID_TOKEN_ISSUER,
) -> dict[str, Any]:
    """Decode and validate an OIDC ``id_token`` received directly from Google over TLS.

    Enforces the exact claim rules of ``jwtkit.verify_and_decode(...,
    verify_signature=False)`` (``iss``, ``aud``, ``exp``, optional ``nbf`` /
    ``iat`` / ``sub`` / ``jti``, plus ``jwtkit.verify_jti`` replay blacklisting)
    per OIDC Core 1.0 §3.1.3.7 without PyJWT/cryptography call-graph overhead.
    """

    if isinstance(credential, bytes):
        try:
            token_str = credential.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OAuth2Error("Invalid id_token") from exc
    elif isinstance(credential, str):
        token_str = credential
    else:
        raise OAuth2Error("Invalid id_token")

    parts = token_str.split(".")
    if len(parts) != 3:
        raise OAuth2Error("Invalid id_token")
    header_b64, payload_b64, _signature_b64 = parts
    _b64url_decode_json_object(header_b64)
    data = _b64url_decode_json_object(payload_b64)

    now = time.time()

    if "iat" in data and _parse_int_claim(data, "iat") > now:
        raise OAuth2Error("Invalid id_token")

    if "nbf" in data and _parse_int_claim(data, "nbf") > now:
        raise OAuth2Error("Invalid id_token")

    if "exp" not in data or _parse_int_claim(data, "exp") <= now:
        raise OAuth2Error("Invalid id_token")

    issuer = _configured_google_issuer(default_issuer)
    if issuer is not None:
        iss = data.get("iss")
        if not isinstance(iss, str):
            raise OAuth2Error("Invalid id_token")
        if isinstance(issuer, str):
            if iss != issuer:
                raise OAuth2Error("Invalid id_token")
        else:
            try:
                matched = iss in issuer
            except TypeError as exc:
                raise OAuth2Error("Invalid id_token") from exc
            if not matched:
                raise OAuth2Error("Invalid id_token")

    expected_aud = getattr(app, "client_id", None)
    aud_claim = data.get("aud")
    if expected_aud is None:
        if aud_claim:
            raise OAuth2Error("Invalid id_token")
    else:
        if not aud_claim:
            raise OAuth2Error("Invalid id_token")
        if isinstance(aud_claim, str):
            aud_values = [aud_claim]
        elif isinstance(aud_claim, list) and all(isinstance(item, str) for item in aud_claim):
            aud_values = aud_claim
        else:
            raise OAuth2Error("Invalid id_token")
        if expected_aud not in aud_values:
            raise OAuth2Error("Invalid id_token")

    if "sub" in data and not isinstance(data["sub"], str):
        raise OAuth2Error("Invalid id_token")

    if "jti" in data and not isinstance(data["jti"], str):
        raise OAuth2Error("Invalid id_token")

    jwtkit.verify_jti(data)
    return data


class FastGoogleOAuth2Adapter(GoogleOAuth2Adapter):
    """``GoogleOAuth2Adapter`` with stdlib direct-TLS JWT decode and 1-read standby preload."""

    def _decode_id_token(self, app: Any, id_token: Any) -> dict[str, Any]:
        if self.did_fetch_access_token:
            return _decode_direct_tls_id_token(
                app,
                id_token,
                default_issuer=self.id_token_issuer,
            )
        return google_views._verify_and_decode(app, id_token, verify_signature=True)

    def complete_login(self, request: HttpRequest, app: Any, token: Any, **kwargs: Any) -> Any:
        response = kwargs["response"]
        id_token = response.get("id_token")
        if id_token:
            data = self._decode_id_token(app, id_token)
            if self.fetch_userinfo and "picture" not in data:
                info = self._fetch_user_info(token.token)
                picture = info.get("picture")
                if picture:
                    data["picture"] = picture
        else:
            data = self._fetch_user_info(token.token)

        login = self.get_provider().sociallogin_from_response(request, data)
        uid = getattr(getattr(login, "account", None), "uid", "") or ""
        if uid and hasattr(login, "__dict__"):
            emails = verified_social_emails(getattr(login, "email_addresses", ()))
            if emails:
                preload_socialaccount_or_candidates(
                    login,
                    provider=self.provider_id,
                    uid=uid,
                    emails=emails,
                )
            else:
                account = lookup_socialaccount_with_conflict(self.provider_id, uid)
                if account is not None:
                    login._dtc_preloaded_socialaccount = account
                else:
                    login._dtc_preloaded_socialaccount_miss = (self.provider_id, uid)
        return login


google_oauth2_callback = OAuth2CallbackView.adapter_view(FastGoogleOAuth2Adapter)
