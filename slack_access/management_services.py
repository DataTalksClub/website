"""Shared, authorized management services for the HTML and JSON adapters."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any
from uuid import UUID

from community_base.kernel.services import ServiceContext
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery

from core.audit import AuditWriteContext, record_audit_event
from core.idempotency import execute_idempotent, hash_idempotency_key
from core.models import AuditEvent
from management_auth.constants import MAX_BULK_ITEMS
from management_auth.models import APIPrincipal

from . import moderator_decisions, request_details, services
from .models import (
    Application,
    JoinObservation,
    LinkedInEvidence,
    Membership,
    MonitorState,
    RosterMember,
)

_review_queue_preloaded: ContextVar[dict[str, Any] | None] = ContextVar(
    "slack_review_queue_preloaded", default=None
)
_studio_principal: ContextVar[Any | None] = ContextVar("slack_studio_principal", default=None)
_studio_impersonator: ContextVar[int | None] = ContextVar("slack_studio_impersonator", default=None)


@contextmanager
def use_studio_principal(principal: Any, *, impersonator_id: int | None = None) -> Iterator[None]:
    """Reuse the freshly authorized ``StudioPrincipal`` from ``@capability_required``.

    ``authorize_studio_request`` has just reloaded the user row, verified
    ``is_active``, ``is_staff``, ``identity_state_eligible``, and checked the
    capability's ``django_permission`` on this request. Carrying that principal
    into the shared service avoids repeating the four-way ``_actor`` lookup
    while preserving full DB verification for direct and API callers.
    """

    token = _studio_principal.set(principal)
    impersonation_token = _studio_impersonator.set(impersonator_id)
    try:
        yield
    finally:
        _studio_impersonator.reset(impersonation_token)
        _studio_principal.reset(token)


@contextmanager
def capture_review_queue_preloaded() -> Iterator[dict[str, Any]]:
    """Capture per-row profile and membership data from ``list_applications``.

    Studio's review view needs the applicant's name, company, links and
    confirmed-membership flag alongside the schema-constrained list response.
    Capturing them from the same ``select_related`` query avoids three extra
    queries in ``review_queue_context`` without changing the API schema.
    """

    sink: dict[str, Any] = {"profiles": {}, "confirmed_user_ids": set()}
    token = _review_queue_preloaded.set(sink)
    try:
        yield sink
    finally:
        _review_queue_preloaded.reset(token)


@dataclass
class SlackManagementError(ValueError):
    status: int
    code: str
    message: str

    def __post_init__(self):
        super().__init__(self.message)


class SlackCommandDenied(PermissionDenied):
    """A domain refusal raised after the command resolved its authorized actor."""


def _actor(context: ServiceContext, *, ban=False, permission=None):
    reference = context.actor_ref or ""
    kind, _, identifier = reference.partition(":")
    effective_permission = permission or (
        "slack_access.ban_members" if ban else "slack_access.review_applications"
    )
    actor: Any
    principal = _studio_principal.get()
    if (
        kind == "user"
        and principal is not None
        and getattr(getattr(principal, "user", None), "pk", None) is not None
        and str(principal.user.pk) == identifier
        and getattr(getattr(principal, "capability", None), "django_permission", None)
        == effective_permission
    ):
        actor = principal.user
        actor._explicit_perm_checked = effective_permission
        actor._has_explicit_perm = True
        actor._identity_eligible_checked = True
        services.reviewer(actor, ban=ban, permission=permission)
        return actor
    try:
        if kind == "user":
            app_label, codename = effective_permission.split(".", 1)
            actor = (
                get_user_model()
                .objects.select_related("identity")
                .annotate(
                    _direct_perm=Exists(
                        Permission.objects.filter(
                            user=OuterRef("pk"),
                            content_type__app_label=app_label,
                            codename=codename,
                        )
                    ),
                    _group_perm=Exists(
                        Permission.objects.filter(
                            group__user=OuterRef("pk"),
                            content_type__app_label=app_label,
                            codename=codename,
                        )
                    ),
                )
                .get(pk=int(identifier))
            )
            actor._explicit_perm_checked = effective_permission
            actor._has_explicit_perm = bool(actor._direct_perm or actor._group_perm)
        elif kind == "api_principal":
            actor = APIPrincipal.objects.select_related("user").get(pk=identifier)
        else:
            raise PermissionDenied
    except (ValueError, get_user_model().DoesNotExist, APIPrincipal.DoesNotExist):
        raise PermissionDenied("Slack management permission is required.") from None
    services.reviewer(actor, ban=ban, permission=permission)
    return actor


def _payload(payload, allowed):
    if not isinstance(payload, dict) or set(payload) - set(allowed):
        raise SlackManagementError(400, "invalid_fields", "Use only the documented fields.")


def _integer(value, *, minimum=1, maximum=2147483647):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 10:
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        raise SlackManagementError(400, "invalid_identifier", "Use a valid bounded integer.")
    return value


def _page(payload):
    return (
        _integer(payload.get("after", 0), minimum=0),
        _integer(payload.get("limit", 50), maximum=100),
    )


def _uuid(value):
    if not isinstance(value, str):
        raise SlackManagementError(400, "invalid_identifier", "Use a canonical UUID identifier.")
    try:
        parsed = UUID(value)
    except ValueError:
        raise SlackManagementError(
            400, "invalid_identifier", "Use a canonical UUID identifier."
        ) from None
    if str(parsed) != value:
        raise SlackManagementError(400, "invalid_identifier", "Use a canonical UUID identifier.")
    return value


def _bio(application) -> str:
    """The applicant's profile bio for staff review; empty when the profile has none.

    The list query joins the user and its profile, so this is a cached
    attribute read, never a statement per row. A row read without that join
    (a review command's reread) reports no bio rather than querying per row;
    the review path uses the lean summary and never calls this.
    """

    user = getattr(application, "user", None)
    # RelatedObjectDoesNotExist subclasses AttributeError, so a profile the
    # join found missing reads as empty without another round trip.
    profile = getattr(user, "learner_profile", None) if user is not None else None
    return str(getattr(profile, "about_me", "") or "").strip()


def _summary(application):
    """The lean review-result shape: identifiers and state, never review data."""

    return {
        "id": str(application.public_id),
        "user_id": application.user_id,
        "state": application.state,
        "sponsor_id": str(application.sponsor.public_id)
        if application.sponsor is not None
        else None,
        "approval_source": application.approval_source,
    }


def _detailed(application, *, include_attribution=False):
    """The scoped queue read with applicant identifiers and review evidence."""

    linkedin = _linkedin(application)
    result = {
        **_summary(application),
        "email": application.user.email or None,
        "application_code": linkedin["code"] if linkedin is not None else None,
        "bio": _bio(application),
        "linkedin": linkedin,
    }
    if include_attribution:
        result.update(
            heard_from=application.heard_from,
            heard_from_other=application.heard_from_other,
            heard_from_label=application.get_heard_from_display(),
        )
    return result


def _linkedin(application):
    """The reviewer's view of LinkedIn ownership evidence, or ``None``."""

    try:
        evidence = application.linkedin_evidence
    except LinkedInEvidence.DoesNotExist:
        return None
    return {
        "status": evidence.status,
        "code": evidence.code,
        "profile_url": evidence.profile_url,
        "post_url": evidence.post_url,
        "issue": evidence.issue,
        "submitted_at": evidence.submitted_at.isoformat() if evidence.submitted_at else None,
        "reviewed_at": evidence.reviewed_at.isoformat() if evidence.reviewed_at else None,
        "reviewed_by_id": evidence.reviewed_by_id,
    }


def _audit(action, context, actor, *, metadata=None, target="slack-management"):
    principal_id = actor.pk if isinstance(actor, APIPrincipal) else None
    actor_id = actor.user_id if isinstance(actor, APIPrincipal) else actor.pk
    scope = f"{action}:{context.actor_ref}"
    record_audit_event(
        action=action,
        target_type="slack.management",
        target_label=target,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext.from_service_context(
            context,
            actor_id=actor_id,
            api_principal_id=principal_id,
            idempotency_key_hash=(
                hash_idempotency_key(scope, context.idempotency_key)
                if context.idempotency_key
                else ""
            ),
        ),
        metadata=metadata or {},
    )


def _audited_effect(action, context, actor, command):
    try:
        result = command()
    except (moderator_decisions.StaffApprovalDenied, services.SlackReviewerDenied):
        raise
    except PermissionDenied as error:
        raise SlackCommandDenied(*error.args) from error
    _audit(action, context, actor, metadata=result)
    return result


def _command_key(context):
    if not context.idempotency_key:
        raise SlackManagementError(400, "idempotency_required", "An idempotency key is required.")
    return context.idempotency_key


def _command(action, payload, context, actor, command):
    result = execute_idempotent(
        scope=f"{action}:{context.actor_ref}",
        key=_command_key(context),
        request=payload,
        command=lambda: _audited_effect(action, context, actor, command),
        insert_first=action == "slack.applications.linkedin_review",
    )
    return {**result.value, "replayed": result.replayed}


def _populate_queue_preloaded(sink: dict[str, Any], rows: list[Application]) -> None:
    profiles: dict[int, dict[str, Any]] = {}
    confirmed_user_ids: set[int] = set()
    for row in rows:
        user = getattr(row, "user", None)
        profile = getattr(user, "learner_profile", None) if user is not None else None
        full_name = ""
        if user is not None and hasattr(user, "get_full_name"):
            full_name = (user.get_full_name() or "").strip()
        bio = str(getattr(profile, "about_me", "") or "").strip()
        company = str(getattr(profile, "company_name", "") or "").strip()
        links = [
            (label, url)
            for name, label in request_details.LINK_LABELS
            if (url := str(getattr(profile, name, "") or "").strip()).startswith(
                ("http://", "https://")
            )
        ]
        profiles[row.user_id] = {
            "bio": bio,
            "name": full_name,
            "company": company,
            "links": links,
        }
        membership = getattr(user, "slack_membership", None) if user is not None else None
        roster = getattr(membership, "roster_account", None) if membership is not None else None
        if (
            membership is not None
            and membership.present
            and membership.banned_at is None
            and getattr(roster, "slack_state", None) != RosterMember.SlackState.DEACTIVATED
        ):
            confirmed_user_ids.add(row.user_id)
    sink["profiles"] = profiles
    sink["confirmed_user_ids"] = confirmed_user_ids


def list_applications(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"after", "limit", "state", "attribution_for"})
    after, limit = _page(payload)
    state = payload.get("state", Application.State.PENDING)
    if not isinstance(state, str) or state not in Application.State.values:
        raise SlackManagementError(400, "invalid_state", "Choose a documented application state.")
    sink = _review_queue_preloaded.get()
    attribution_for = None
    if "attribution_for" in payload:
        try:
            attribution_for = UUID(str(payload["attribution_for"]))
        except ValueError:
            raise SlackManagementError(
                400, "invalid_identifier", "Use an application UUID."
            ) from None
    relations = ["sponsor", "linkedin_evidence", "user__learner_profile"]
    if sink is not None:
        relations.append("user__slack_membership__roster_account")
    queryset = Application.objects.filter(pk__gt=after)
    if sink is not None and state == Application.State.PENDING:
        has_membership = Exists(
            Membership.objects.filter(user_id=OuterRef("user_id"), present=True)
        )
        has_banned_membership = Exists(
            Membership.objects.filter(user_id=OuterRef("user_id"), banned_at__isnull=False)
        )
        from .review_requests import INVITED, with_latest_request

        queryset = with_latest_request(queryset).filter(
            Q(state=Application.State.PENDING)
            | (
                Q(state=Application.State.APPROVED)
                & Q(joined_at__isnull=True)
                & Q(redirect_consumed_at__isnull=False)
                & Q(review_requested_at__isnull=False)
                & ~INVITED
                & ~has_membership
                & ~has_banned_membership
            )
        )
    else:
        queryset = queryset.filter(state=state)
    rows = list(queryset.select_related(*relations).order_by("pk")[: limit + 1])
    page_rows = rows[:limit]
    if sink is not None:
        _populate_queue_preloaded(sink, page_rows)
    _audit("slack.applications.list", context, actor, metadata={"row_count": len(page_rows)})
    return {
        "applications": [
            _detailed(row, include_attribution=sink is not None or row.public_id == attribution_for)
            for row in page_rows
        ],
        "next_after": rows[limit - 1].pk if len(rows) > limit else None,
    }


def review_application(payload, *, context: ServiceContext):
    return _review_application(payload, context, _actor(context), _command)


def _review_application(payload, context, actor, execute):
    _payload(payload, {"application_id", "action", "expected_state", "reason"})
    identifier = _uuid(payload.get("application_id"))
    action = payload.get("action")
    if (
        action not in ("approve", "reject")
        or payload.get("expected_state") != Application.State.PENDING
        or (action == "approve" and "reason" in payload)
    ):
        raise SlackManagementError(
            400, "invalid_review", "Review a pending application explicitly."
        )

    @transaction.atomic
    def effect():
        # The row lock below serializes concurrent reviews of this
        # application, so the 404/409 fast path keeps its mapping. The graph
        # lock is taken once, authoritatively, inside services.review before
        # any write; taking it here too cost a primary round trip per review.
        # PostgreSQL cannot lock the nullable sponsor side of the outer join.
        application = (
            Application.objects.select_for_update(of=("self",))
            .select_related("sponsor")
            .filter(public_id=identifier)
            .first()
        )
        if application is None:
            raise SlackManagementError(404, "not_found", "The application was not found.")
        if application.state != Application.State.PENDING:
            raise SlackManagementError(409, "state_conflict", "The application state has changed.")
        reviewed = services.review_in_transaction(
            actor,
            application.pk,
            approve=action == "approve",
            reason=payload.get("reason", ""),
            impersonator_id=_studio_impersonator.get(),
        )
        # The review service rereads the row without its sponsor; reuse the
        # sponsor joined above (same lock-held row) so _summary skips a reload.
        reviewed.sponsor = application.sponsor
        return {"application": _summary(reviewed)}

    try:
        with moderator_decisions.audit_staff_approval_denial():
            return execute("slack.applications.review", payload, context, actor, effect)
    except moderator_decisions.StaffApprovalDenied as error:
        raise SlackManagementError(403, error.code, error.message) from error


def review_linkedin_evidence(payload, *, context: ServiceContext):
    """Review submitted or previously mismatched LinkedIn evidence."""

    return _review_linkedin_evidence(payload, context, _actor(context), _command)


def _checklist_confirmed(checklist):
    return (
        isinstance(checklist, dict)
        and set(checklist) == set(services.LINKEDIN_CHECKLIST)
        and all(value is True for value in checklist.values())
    )


def _review_linkedin_evidence(payload, context, actor, execute):
    _payload(payload, {"application_id", "outcome", "issue", "checklist", "expected_status"})
    identifier = _uuid(payload.get("application_id"))
    outcome = payload.get("outcome")
    issue = payload.get("issue", "")
    checklist = payload.get("checklist", {})
    confirmed = _checklist_confirmed(checklist)
    if (
        not isinstance(outcome, str)
        or outcome not in services.LINKEDIN_OUTCOMES
        or payload.get("expected_status") not in services.LINKEDIN_REVIEWABLE_STATUSES
        or not isinstance(checklist, dict)
        or (outcome == "verify" and (not confirmed or issue not in ("", None)))
        or (outcome == "mismatch" and issue not in LinkedInEvidence.Issue.values)
    ):
        raise SlackManagementError(
            400,
            "invalid_linkedin_review",
            "Verify only with every checklist item passing, or mark mismatched with a reason.",
        )

    def effect():
        # The executor holds the transaction through audit and completion.
        # The graph lock precedes every moderation write. Start at the evidence
        # so both joins are inner joins and PostgreSQL locks all three rows.
        services._lock()
        current = (
            LinkedInEvidence.objects.select_for_update()
            .select_related("application__user")
            .filter(application__public_id=identifier)
            .first()
        )
        if current is None:
            if not Application.objects.select_for_update().filter(public_id=identifier).exists():
                raise SlackManagementError(404, "not_found", "The application was not found.")
            raise SlackManagementError(
                409, "state_conflict", "The LinkedIn evidence is no longer awaiting review."
            )
        application = current.application
        if (
            application.state != Application.State.PENDING and not services.appealing(application)
        ) or current.status not in services.LINKEDIN_REVIEWABLE_STATUSES:
            raise SlackManagementError(
                409, "state_conflict", "The LinkedIn evidence is no longer awaiting review."
            )
        services.reviewer(actor)
        evidence = services._review_linkedin_locked(
            actor, application, current, outcome=outcome, issue=issue or "", confirmed=confirmed
        )
        # The audit row and replay record carry no URLs or code.
        return {
            "application": _summary(application),
            "linkedin_status": evidence.status,
            "issue": evidence.issue,
        }

    return execute("slack.applications.linkedin_review", payload, context, actor, effect)


def _batch_item(action, _payload, context, actor, command):
    # Roll back a refused command before the approval handler records its denial.
    with transaction.atomic():
        return _audited_effect(action, context, actor, command)


def _batch_outcome(identifier, *, review, fields, context, actor):
    application_id = None
    try:
        application_id = _uuid(identifier)
        result = review({**fields, "application_id": application_id}, context, actor, _batch_item)
    except SlackManagementError as error:
        code, message = error.code, error.message
    except SlackCommandDenied as error:
        code, message = "review_denied", str(error) or "The Slack command was refused."
    except PermissionDenied:
        code, message = "permission_denied", "Slack management permission is denied."
    except ValueError:
        code, message = "invalid_request", "The management request is invalid."
    else:
        return {"application_id": application_id, "result": result}
    return {"application_id": application_id, "error": {"code": code, "message": message}}


def _review_batch(action, payload, context, actor, review, fields):
    identifiers = payload.get("application_ids")
    if not isinstance(identifiers, list) or not 1 <= len(identifiers) <= MAX_BULK_ITEMS:
        raise SlackManagementError(400, "invalid_batch", "Supply between 1 and 100 applications.")
    # Bind the key to the full ordered request before committing any item. Each
    # item then commits its outcome with its effects so a retry can resume a
    # partial request without repeating a decision or its delivery.
    key = _command_key(context)
    batch = execute_idempotent(
        scope=f"{action}:{context.actor_ref}",
        key=key,
        request=payload,
        command=lambda: _audited_effect(
            action, context, actor, lambda: {"item_count": len(identifiers)}
        ),
    )
    results = []
    for index, identifier in enumerate(identifiers):
        outcome = execute_idempotent(
            scope=f"{action}:{batch.record_id}:{index}",
            key=key,
            request={},
            command=partial(
                _batch_outcome,
                identifier,
                review=review,
                fields=fields,
                context=context,
                actor=actor,
            ),
        )
        results.append(outcome.value)
    return {"results": results}


def approve_batch(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"application_ids"})
    return _review_batch(
        "slack.applications.approve_batch",
        payload,
        context,
        actor,
        _review_application,
        {"action": "approve", "expected_state": Application.State.PENDING},
    )


def linkedin_verify_batch(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"application_ids", "checklist"})
    checklist = payload.get("checklist")
    if not _checklist_confirmed(checklist):
        raise SlackManagementError(
            400, "invalid_linkedin_review", "Confirm every checklist item before verifying."
        )
    return _review_batch(
        "slack.applications.linkedin_verify_batch",
        payload,
        context,
        actor,
        _review_linkedin_evidence,
        {
            "outcome": "verify",
            "expected_status": LinkedInEvidence.Status.SUBMITTED,
            "checklist": checklist,
        },
    )


def join_report(payload, *, context: ServiceContext):
    actor = _actor(context)
    _payload(payload, {"after", "limit", "classification"})
    after, limit = _page(payload)
    query = JoinObservation.objects.filter(pk__gt=after).exclude(classification="historical")
    classification = payload.get("classification")
    if classification is not None:
        if not isinstance(classification, str) or classification not in {
            "website_approved",
            "outside_flow",
            "unknown",
        }:
            raise SlackManagementError(
                400, "invalid_classification", "Choose a join classification."
            )
        query = query.filter(classification=classification)
    monitor_qs = MonitorState.objects.filter(key="slack-joins")
    rows = list(
        query.annotate(
            _monitor_baseline=Subquery(monitor_qs.values("baseline_at")[:1]),
            _monitor_last_success=Subquery(monitor_qs.values("last_success_at")[:1]),
        )
        .order_by("pk")
        .values_list(
            "pk",
            "slack_user_id",
            "inviter_slack_id",
            "classification",
            "application__public_id",
            "application__sponsor__public_id",
            "observed_at",
            "joined_at",
            "_monitor_baseline",
            "_monitor_last_success",
        )[: limit + 1]
    )
    if rows:
        baseline_at, last_success_at = rows[0][8], rows[0][9]
    else:
        monitor_row = monitor_qs.values_list("baseline_at", "last_success_at").first()
        baseline_at, last_success_at = monitor_row if monitor_row is not None else (None, None)
    page_rows = rows[:limit]
    _audit("slack.joins.report", context, actor, metadata={"row_count": len(page_rows)})
    return {
        "joins": [
            {
                "id": pk,
                "slack_user_id": slack_user_id,
                "inviter_slack_id": inviter_slack_id,
                "classification": row_classification,
                "application_id": str(application_public_id)
                if application_public_id is not None
                else None,
                "sponsor_id": (
                    str(sponsor_public_id)
                    if application_public_id is not None and sponsor_public_id is not None
                    else None
                ),
                "observed_at": observed_at.isoformat(),
                "joined_at": joined_at.isoformat() if joined_at else None,
            }
            for (
                pk,
                slack_user_id,
                inviter_slack_id,
                row_classification,
                application_public_id,
                sponsor_public_id,
                observed_at,
                joined_at,
                _baseline,
                _last_success,
            ) in page_rows
        ],
        "next_after": rows[limit - 1][0] if len(rows) > limit else None,
        "monitor": {
            "baseline_at": baseline_at.isoformat() if baseline_at else None,
            "last_success_at": last_success_at.isoformat() if last_success_at else None,
        },
    }


def _destination_result(status):
    return {
        "source": status["source"],
        "rotated_at": status["rotated_at"].isoformat() if status["rotated_at"] else None,
        "rotated_by_id": status["rotated_by_id"],
    }


def destination_status(payload, *, context: ServiceContext):
    """Whether the upstream invite is configured; never the value itself."""

    actor = _actor(context, permission=services.DESTINATION_PERMISSION)
    _payload(payload, set())
    result = _destination_result(services.destination_status())
    _audit("slack.destination.status", context, actor, metadata={"source": result["source"]})
    return result


def rotate_destination(payload, *, context: ServiceContext):
    """Write-only: store a new upstream invite encrypted, audit who and when."""

    actor = _actor(context, permission=services.DESTINATION_PERMISSION)
    _payload(payload, {"invite_url"})
    value = payload.get("invite_url")
    if not isinstance(value, str) or not services._valid_destination(value.strip()):
        raise SlackManagementError(
            400,
            "invalid_destination",
            "Enter an https://join.slack.com/t/... invitation link.",
        )

    @transaction.atomic
    def effect():
        services._lock()
        services.rotate_destination(actor, value)
        # The audit row and the replay record get this projection only.
        return _destination_result(services.destination_status())

    return _command("slack.destination.rotate", payload, context, actor, effect)
