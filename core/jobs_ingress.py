"""Bind signed Relay callbacks to durable jobs on the primary."""

import json
import uuid

from community_base.jobs import ingress
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import HandlerDefinition, RegistryError, handler_definition
from community_base.jobs.runner import DEFAULT_LEASE_SECONDS, run_intent
from community_base.kernel.conf import get
from django.conf import settings
from django.db import DatabaseError, IntegrityError, connections, transaction
from django.db.models import Q
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from core.job_handoffs import WORKER_OWNED_HANDLERS


def _bind_intent(
    intent_id: uuid.UUID, task_id: str, correlation_id: str
) -> tuple[JobIntent, HandlerDefinition] | JsonResponse:
    status = JobIntent.Status
    try:
        with transaction.atomic():
            # The task id is unique, and the callback names one intent. Read
            # both candidates in the same round trip.
            rows = list(
                JobIntent.objects.filter(Q(pk=intent_id) | Q(external_id=task_id))
                .only("handler", "external_id", "correlation_id", "status", "attempts")
                .order_by()
            )
            bound = next((row for row in rows if row.external_id == task_id), None)
            if bound is not None:
                if bound.pk != intent_id or not (
                    (bound.status == status.SUBMITTED and bound.attempts == 0)
                    or bound.status == status.FAILED
                ):
                    return ingress._error("replayed_task", 409)
                intent = bound
            elif rows:
                (intent,) = rows
                if intent.external_id:
                    return ingress._error("intent_already_submitted", 409)
            else:
                return ingress._error("unknown_intent", 404)

            try:
                definition = handler_definition(intent.handler)
            except RegistryError:
                return ingress._error("unknown_handler", 409)

            updates = {}
            if not intent.external_id:
                updates["external_id"] = task_id
                if intent.status == status.PENDING:
                    updates["status"] = status.SUBMITTED
            if not intent.correlation_id:
                updates["correlation_id"] = correlation_id
            if updates:
                updated = JobIntent.objects.filter(
                    pk=intent.pk,
                    external_id=intent.external_id,
                    correlation_id=intent.correlation_id,
                    status=intent.status,
                    attempts=intent.attempts,
                ).update(updated_at=timezone.now(), **updates)
                if not updated:
                    # The submitter, worker, or another callback got there first.
                    return ingress._error("job_retryable", 503)
            return intent, definition
    except IntegrityError:
        # A concurrent submission bound the same Relay task to another intent.
        return ingress._error("replayed_task", 409)


def _worker_owned_handler(intent_id: uuid.UUID, task_id: str) -> str | None:
    if "replica" not in connections or connections["default"].in_atomic_block:
        return None
    try:
        handler = (
            JobIntent.objects.using("replica")
            .filter(
                pk=intent_id,
                external_id=task_id,
                handler__in=WORKER_OWNED_HANDLERS,
                status=JobIntent.Status.SUBMITTED,
                attempts=0,
            )
            .exclude(correlation_id="")
            .order_by()
            .values_list("handler", flat=True)
            .first()
        )
    except DatabaseError:
        return None
    if handler is None:
        return None
    try:
        return handler if not handler_definition(handler).chunked else None
    except RegistryError:
        return None


def _queued() -> JsonResponse:
    return JsonResponse({"status": "ok", "result": "queued"})


@csrf_exempt
def run_job(request: HttpRequest) -> JsonResponse:
    if not getattr(settings, "RELAY_JOB_WORKER_HANDOFF", False) or get("JOBS_BACKEND") != "relay":
        return ingress.run_job(request)
    if request.method != "POST":
        return ingress._error("method_not_allowed", 405)
    body = request.body
    if len(body) > ingress.MAX_INGRESS_BODY_BYTES:
        return ingress._error("body_too_large", 400)
    auth_error = ingress._verify_request(request, body)
    if auth_error is not None:
        return auth_error
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ingress._error("invalid_payload", 400)
    if not isinstance(document, dict):
        return ingress._error("invalid_payload", 400)
    intent_id = ingress._intent_id(document.get("intent_id"))
    has_schedule = isinstance(document.get("schedule_name"), str)
    if (intent_id is None) == (not has_schedule):
        return ingress._error("invalid_payload", 400)
    if intent_id is None:
        return ingress.run_job(request)

    task_id = request.headers["X-Relay-Task-Id"]
    # When the standby shows this exact binding, the job is already durable.
    # If the worker has since progressed it, this is still a valid receipt.
    worker_handler = _worker_owned_handler(intent_id, task_id)
    if worker_handler is not None:
        request.META["dtc.job_handler"] = worker_handler
        return _queued()
    bound = _bind_intent(intent_id, task_id, request.headers["X-Relay-Correlation-Id"])
    if isinstance(bound, JsonResponse):
        return bound
    intent, definition = bound
    request.META["dtc.job_handler"] = intent.handler
    if intent.handler in WORKER_OWNED_HANDLERS and not definition.chunked:
        if intent.status not in JobIntent.CLAIMABLE_STATUSES:
            return ingress._error("job_retryable", 503)
        return _queued()

    result = run_intent(intent_id, worker_id=f"relay:{task_id}")
    if result in {"failed", "not_claimed"}:
        return ingress._error("job_retryable", 503)
    if result in {"dead", "lease_lost"}:
        return ingress._error("job_failed", 422)
    if definition.chunked:
        return JsonResponse(
            {"status": "accepted", "lease_seconds": DEFAULT_LEASE_SECONDS}, status=202
        )
    return JsonResponse({"status": "ok", "result": result})
