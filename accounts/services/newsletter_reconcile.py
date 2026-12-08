"""Daily reconciliation of the site's newsletter consent with Relay ``dtc-newsletter``.

Every confirmed address with a ticked newsletter box -- a course
registration, an event registration or an account subscribed on the site --
is compared with Relay ``dtc``/``dtc-newsletter``.  An address that is not
subscribed there and holds no opt-out (global, audience or client unsubscribe,
hard bounce, complaint) is a *gap*; an applying run pushes each gap through
``push_consent`` with its consent source and consent date as tags, plus a
per-run tag that ``manage.py undo_subscriptions --tag`` on Relay can undo.

Pushing is switched on by ``settings.NEWSLETTER_RECONCILE_APPLY``; without it a
run only counts.  Counts are the only output: addresses never reach logs,
alerts or the run row.  A run is bounded in time; when gaps remain it queues
a continuation job.
"""

from __future__ import annotations

import csv
import logging
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests
from community_base.kernel.conf import get
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from accounts.services.newsletter_relay import (
    API_KEY_SETTING,
    OPT_OUT_REASONS,
    RELAY_AUDIENCE,
    RELAY_CLIENT,
    consent_tags,
    push_consent,
    relay_opt_out_reason,
)

logger = logging.getLogger(__name__)

SOURCE_COURSE = "course registration"
SOURCE_EVENT = "event registration"
SOURCE_ACCOUNT = "account"
# Gaps older than this mean the automatic push did not work (AC3).
STALE_AFTER = timedelta(hours=24)
# Keep one invocation well inside the job lease (300 s).
TIME_BUDGET_SECONDS = 200
EXPORT_TIMEOUT_SECONDS = 120
# Relay calls per run are paced: the unpaced 2026-12-08 04:30 run made >1,100
# calls in ~3 minutes and the edge answered HTTP 403.  Each candidate costs two
# calls (opt-out read, push).  A run paced at ~2 calls/s still drew a refusal
# after ~230 checks, so the default is ~1 call/s.
CALL_INTERVAL_SECONDS = 1.0
# A retryable failure (429, 5xx, timeout) backs off 2, 4, 8 s before giving up.
BACKOFF_SECONDS = (2.0, 4.0, 8.0)
# A 429 is the edge's per-IP budget (Relay docs: wait, then retry): cool down
# longer before giving up on it.
RATE_LIMIT_COOLDOWN_SECONDS = (20.0, 40.0)
# An edge/rate-limit refusal, or this many failed candidates in a row, halts the
# run: the rest is deferred to a delayed continuation instead of hammering Relay.
HALT_STATUSES = frozenset({403, 429})
MAX_CONSECUTIVE_FAILURES = 5


@dataclass
class Consent:
    source: str
    consented_at: datetime


def _keep_earliest(found: dict[str, Consent], email: str, consent: Consent) -> None:
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return
    current = found.get(email)
    if current is None or consent.consented_at < current.consented_at:
        found[email] = consent


def _site_opt_outs(user_ids) -> dict[int, datetime]:
    """Members who turned the newsletter off on the site, and when."""

    from accounts.models import User

    rows = User.objects.filter(
        pk__in=set(user_ids),
        newsletter_subscribed=False,
        newsletter_preference_changed_at__isnull=False,
    ).values_list("pk", "newsletter_preference_changed_at")
    return {pk: changed_at for pk, changed_at in rows if changed_at is not None}


def opted_in_consents(counts: Counter) -> dict[str, Consent]:
    """Every confirmed, ticked consent on the site, earliest per address."""

    from community_base.events.models import EventRegistration

    from accounts.models import User
    from courses.models import CourseRegistration

    found: dict[str, Consent] = {}
    course_rows = list(
        CourseRegistration.objects.filter(
            accepted_newsletter=True, email_confirmed=True
        ).values_list(
            "email_normalized", "email", "user_id", "email_confirmation_confirmed_at", "created_at"
        )
    )
    Status = EventRegistration.Status
    event_rows = list(
        EventRegistration.objects.filter(
            newsletter_consent=True,
            status__in=[Status.CONFIRMED, Status.ATTENDED],
            verified_at__isnull=False,
        ).values_list("normalized_email", "user_id", "newsletter_consented_at", "verified_at")
    )
    opt_outs = _site_opt_outs(
        [row[2] for row in course_rows if row[2]] + [row[1] for row in event_rows if row[1]]
    )

    for email_normalized, email, user_id, confirmed_at, created_at in course_rows:
        moment = confirmed_at or created_at
        if user_id in opt_outs and opt_outs[user_id] > moment:
            counts["excluded_site_opt_out"] += 1
            continue
        counts["course_registrations"] += 1
        _keep_earliest(found, email_normalized or email, Consent(SOURCE_COURSE, moment))

    for email, user_id, consented_at, verified_at in event_rows:
        moment = consented_at or verified_at
        if user_id in opt_outs and opt_outs[user_id] > moment:
            counts["excluded_site_opt_out"] += 1
            continue
        counts["event_registrations"] += 1
        _keep_earliest(found, email, Consent(SOURCE_EVENT, moment))

    accounts = User.objects.filter(newsletter_subscribed=True).exclude(
        Q(email="") | Q(email__isnull=True)
    )
    for email, consented_at, changed_at, joined in accounts.values_list(
        "email", "newsletter_consented_at", "newsletter_preference_changed_at", "date_joined"
    ).iterator(chunk_size=5000):
        counts["accounts"] += 1
        _keep_earliest(found, email, Consent(SOURCE_ACCOUNT, consented_at or changed_at or joined))

    counts["opted_in"] = len(found)
    return found


def _truthy(value: str) -> bool:
    return (value or "").strip().lower() in {"true", "1", "yes"}


def relay_list_state() -> dict[str, str]:
    """``dtc-newsletter`` state per address from Relay's full CSV export.

    Values: ``subscribed``, one of ``OPT_OUT_REASONS`` held on the row, or
    ``other`` (pending).  An address without a row is absent.
    """

    response = requests.get(
        f"{str(get('RELAY_BASE_URL')).rstrip('/')}/api/contacts.csv",
        params={"audience": RELAY_AUDIENCE, "client": RELAY_CLIENT, "full": "true"},
        headers={"Authorization": f"Bearer {getattr(settings, API_KEY_SETTING, '')}"},
        stream=True,
        timeout=EXPORT_TIMEOUT_SECONDS,
        allow_redirects=False,
    )
    try:
        if response.status_code != 200:
            # No URL, body or key in the error: they can carry credentials.
            raise RuntimeError(f"relay_export_http_{response.status_code}")
        response.encoding = "utf-8"
        state: dict[str, str] = {}
        for row in csv.DictReader(str(line) for line in response.iter_lines(decode_unicode=True)):
            email = (row.get("email") or "").strip().lower()
            if not email:
                continue
            if _truthy(row.get("global_unsubscribed", "")):
                state[email] = "global_unsubscribe"
            elif _truthy(row.get("hard_bounced", "")):
                state[email] = "hard_bounce"
            elif _truthy(row.get("complained", "")):
                state[email] = "complaint"
            elif row.get("subscription_status") == "unsubscribed":
                state[email] = "client_unsubscribe"
            elif row.get("subscription_status") == "subscribed":
                state[email] = "subscribed"
            else:
                state[email] = "other"
        return state
    finally:
        response.close()


class _Halt(Exception):
    """Relay (or its edge) refused further calls; stop this run."""


class _Pacer:
    """Spaces Relay calls and retries transient failures with backoff."""

    def __init__(self, interval: float):
        self.interval = interval
        self._last = 0.0

    def call(self, function, *args):
        for attempt in range(len(BACKOFF_SECONDS) + 1):
            wait = self._last + self.interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                return function(*args)
            except Exception as error:
                status = getattr(error, "status", None)
                if status in HALT_STATUSES and status != 429:
                    raise _Halt(status) from error
                if not getattr(error, "retryable", False):
                    raise
                if attempt == len(BACKOFF_SECONDS):
                    if status in HALT_STATUSES:
                        raise _Halt(status) from error
                    raise
                if status == 429 and attempt < len(RATE_LIMIT_COOLDOWN_SECONDS):
                    time.sleep(RATE_LIMIT_COOLDOWN_SECONDS[attempt])
                    continue
                time.sleep(BACKOFF_SECONDS[attempt])
        raise AssertionError("unreachable")  # pragma: no cover


def run_tags(consent: Consent, run_day: str) -> list[str]:
    return [
        *consent_tags(consent.source),
        f"consent-date-{consent.consented_at.date().isoformat()}",
        f"newsletter-reconcile-{run_day}",
    ]


def reconcile(*, apply: bool | None = None, now=None, time_budget: float = TIME_BUDGET_SECONDS):
    """Run one reconciliation pass; return its ``NewsletterReconcileRun``."""

    from accounts.models import NewsletterReconcileRun

    apply = settings.NEWSLETTER_RECONCILE_APPLY if apply is None else apply
    now = now or timezone.now()
    run = NewsletterReconcileRun.objects.create(applied=apply)
    counts: Counter = Counter()
    started = time.monotonic()
    try:
        consents = opted_in_consents(counts)
        state = relay_list_state()
        counts["relay_list_rows"] = len(state)
        gaps = []
        for email, consent in consents.items():
            current = state.get(email)
            if current == "subscribed":
                counts["on_list"] += 1
            elif current in OPT_OUT_REASONS:
                counts[f"excluded_{current}"] += 1
            else:
                gaps.append((email, consent))
        counts["candidates"] = len(gaps)
        run_day = now.date().isoformat()
        remaining = 0
        pacer = _Pacer(
            float(getattr(settings, "NEWSLETTER_RECONCILE_CALL_INTERVAL", CALL_INTERVAL_SECONDS))
        )
        halted = False
        failures = 0
        for email, consent in gaps:
            if halted or time.monotonic() - started > time_budget:
                counts["deferred"] += 1
                remaining += 1
                continue
            try:
                reason = pacer.call(relay_opt_out_reason, email)
            except _Halt as halt:
                halted = True
                counts["halted"] = 1
                counts[f"halt_http_{halt.args[0] if halt.args else 'unknown'}"] = 1
                counts["deferred"] += 1
                remaining += 1
                continue
            except Exception:
                counts["check_failed"] += 1
                remaining += 1
                failures += 1
                halted = failures >= MAX_CONSECUTIVE_FAILURES
                counts["halted"] = int(halted)
                continue
            failures = 0
            if reason is not None:
                counts[f"excluded_{reason}"] += 1
                continue
            stale = now - consent.consented_at > STALE_AFTER
            counts["gaps"] += 1
            counts["gaps_stale"] += int(stale)
            counts[f"gaps_{consent.source.replace(' ', '_')}"] += 1
            if not apply:
                remaining += 1
                counts["remaining_stale"] += int(stale)
                continue
            try:
                pacer.call(push_consent, email, run_tags(consent, run_day))
            except Exception as error:
                counts["push_failed"] += 1
                counts["remaining_stale"] += int(stale)
                remaining += 1
                failures += 1
                if isinstance(error, _Halt) or failures >= MAX_CONSECUTIVE_FAILURES:
                    halted = True
                    counts["halted"] = 1
                continue
            failures = 0
            counts["pushed"] += 1
        counts["remaining_gaps"] = remaining
        if not counts.get("halted"):
            counts.pop("halted", None)
        run.status = NewsletterReconcileRun.Status.FINISHED
    except Exception as error:
        counts["error"] = 1
        run.status = NewsletterReconcileRun.Status.FAILED
        logger.error(
            "newsletter_reconcile_failed",
            extra={"run_id": run.pk, "error_type": type(error).__name__},
        )
    run.counts = dict(sorted(counts.items()))
    run.finished_at = timezone.now()
    run.save(update_fields=["counts", "status", "finished_at"])
    logger.info(
        "newsletter_reconcile_finished",
        extra={"run_id": run.pk, "applied": apply, "status": run.status, **run.counts},
    )
    return run
