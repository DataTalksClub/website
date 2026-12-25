"""Tell the operator when durable jobs or email deliveries die.

From 9 to 18 December 2026 some 3,700 email deliveries went dead and nobody
was told in a way that could be acted on: the existing transactional alert
travels as ``ops-alert`` mail through the same website to Relay path it
watches, fires once per burst with the count of its first minute (``2``) and
then stays silent until the signal clears, and names neither the purpose nor
the error.

This module only builds the notice.  It never sends it: the production host
runs ``manage.py dead_work_alert`` from cron and mails a non-empty answer
through its own SES account (``deploy/monitors/dead-work-alert.sh``), so the
notice arrives when Relay, the Relay edge or the worker's mail path is the
thing that is broken.

One notice per period, not per row:

- an hourly run reports a group (a job handler with its error, or a mail
  purpose with its reason) that died ``NEW_INCIDENT_MIN`` times or more in the
  hour just ended, and more often in that hour than in all the ``QUIET_BEFORE``
  hours before it: a new incident or a burst, reported once;
- the run of ``DIGEST_HOUR_UTC`` reports every group that died in the last 24
  hours, so an incident that keeps going is repeated once a day and a slow
  one (two dead jobs a day) is still seen.

A delivery does not have to reach the ``dead`` state to be lost.  A Relay
acknowledgement timeout leaves it ``ambiguous`` and kills its job on the first
attempt; a Relay outage longer than the job's retries (about 2 h 25 m) leaves
it ``retryable``; a batch job that dies before it submits leaves its members
``pending``.  In each case the job is dead, so nothing will ever send the mail,
and until 24 Dec 2026 no notice counted it (3,139 ``event-launch`` mails of
15 Dec 2026 among them).  Such a delivery is reported as a mail line too,
marked with the state it was left in, at the time its job died.

A failed step of the worker loop itself (``core.worker_steps``: the schedule
dispatch, the launch recovery) is a dead job under ``worker.<step>``; its line
carries the stored error.

Counts, handler and purpose names and the stored error only.  Never a
recipient address, a payload or mail content.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.utils import timezone

NEW_INCIDENT_MIN = 3
QUIET_BEFORE = timedelta(hours=24)
DIGEST_HOUR_UTC = 7
DIGEST_WINDOW = timedelta(hours=24)
FAILURE_RETENTION = timedelta(days=60)
#: A job that dies on purpose: the seat got a host reminder instead.
EXPECTED_JOB_ERRORS = frozenset({"superseded_by_host_seat"})
MAX_LINES = 40
#: States a delivery can be left in for good once its job is dead.
UNSENT_STATES = ("ambiguous", "retryable", "pending")
WORKER_STEP_PREFIX = "worker."


@dataclass(frozen=True, order=True)
class Group:
    kind: str  # "job" or "mail"
    name: str  # handler or purpose
    error: str  # last_error or reason_code
    #: A mail group's delivery state: ``dead``, or the state a dead job left it in.
    state: str = "dead"


@dataclass
class Report:
    since: datetime
    until: datetime
    digest: bool
    counts: dict[Group, int] = field(default_factory=dict)
    #: Per group: the stored Relay answers (mail) or the stored error of a
    #: worker step (job), most common first.
    details: dict[Group, list[tuple[str, int]]] = field(default_factory=dict)
    #: Certificates that cannot be issued (``courses.services.certificate_health``).
    certificates: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def _window_counts(since: datetime, until: datetime) -> dict[Group, int]:
    from community_base.jobs.models import JobIntent
    from community_base.mail.models import EmailDelivery
    from django.db.models import Count

    counts: dict[Group, int] = {}
    jobs = (
        JobIntent.objects.filter(
            status=JobIntent.Status.DEAD, updated_at__gte=since, updated_at__lt=until
        )
        .exclude(last_error__in=sorted(EXPECTED_JOB_ERRORS))
        # A dead cb_mail.deliver job is the dead delivery below, named by its
        # purpose: counting it here too would report every mail twice.
        .exclude(handler="cb_mail.deliver")
        .values("handler", "last_error")
        .annotate(n=Count("id"))
    )
    for row in jobs:
        counts[Group("job", row["handler"], row["last_error"] or "unknown")] = row["n"]
    mails = (
        EmailDelivery.objects.filter(
            state=EmailDelivery.State.DEAD, updated_at__gte=since, updated_at__lt=until
        )
        .values("purpose", "reason_code")
        .annotate(n=Count("id"))
    )
    for row in mails:
        counts[Group("mail", row["purpose"], row["reason_code"] or "unknown")] = row["n"]
    unsent = (
        _unsent(since, until)
        .values("purpose", "state", "reason_code", "job__last_error")
        .annotate(n=Count("id"))
    )
    for row in unsent:
        error = row["reason_code"] or row["job__last_error"] or "unknown"
        group = Group("mail", row["purpose"], error, state=row["state"])
        counts[group] = counts.get(group, 0) + row["n"]
    return counts


def _unsent(since: datetime, until: datetime):
    """Deliveries a job that died in the window left unsent for good."""

    from community_base.jobs.models import JobIntent
    from community_base.mail.models import EmailDelivery

    return EmailDelivery.objects.filter(
        state__in=UNSENT_STATES,
        job__status=JobIntent.Status.DEAD,
        job__updated_at__gte=since,
        job__updated_at__lt=until,
    )


def _mail_details(group: Group, since: datetime, until: datetime) -> list[tuple[str, int]]:
    """The Relay answers stored for a mail group's dead rows, most common first."""

    from community_base.mail.models import EmailDelivery

    from core.mail_required import LOCAL_METHOD
    from core.models import RelayRequestFailure

    if group.state == EmailDelivery.State.DEAD:
        rows = EmailDelivery.objects.filter(
            state=EmailDelivery.State.DEAD,
            purpose=group.name,
            reason_code="" if group.error == "unknown" else group.error,
            updated_at__gte=since,
            updated_at__lt=until,
        )
    else:
        rows = _unsent(since, until).filter(purpose=group.name, state=group.state)
    keys = list(rows.order_by("-updated_at").values_list("idempotency_key", flat=True)[:500])
    if not keys:
        return []
    latest: dict[str, str] = {}
    for failure in RelayRequestFailure.objects.filter(idempotency_key__in=keys).order_by(
        "created_at", "id"
    ):
        status = f"HTTP {failure.status}" if failure.status else "no HTTP answer"
        if failure.method == LOCAL_METHOD:
            # The site refused it before any request (``core.mail_required``).
            status = "not sent"
        parts = [status, failure.relay_code, failure.detail]
        latest[failure.idempotency_key] = " ".join(part for part in parts if part)
    tally = Counter(latest.values())
    missing = len(keys) - len(latest)
    if missing:
        tally["no stored Relay answer"] += missing
    return tally.most_common(3)


def _worker_step_details(group: Group, since: datetime, until: datetime) -> list[tuple[str, int]]:
    """The errors stored for a failed worker step, most common first."""

    from community_base.jobs.models import JobIntent

    tally: Counter[str] = Counter()
    for payload in JobIntent.objects.filter(
        status=JobIntent.Status.DEAD,
        handler=group.name,
        last_error="" if group.error == "unknown" else group.error,
        updated_at__gte=since,
        updated_at__lt=until,
    ).values_list("payload", flat=True)[:500]:
        payload = payload if isinstance(payload, dict) else {}
        schedule = str(payload.get("schedule") or "")
        text = " ".join(str(payload.get("error") or "no stored message").split())[:300]
        tally[f"{schedule}: {text}" if schedule else text] += 1
    return tally.most_common(3)


def build_report(now: datetime | None = None, *, digest: bool | None = None) -> Report | None:
    """The notice due at ``now``, or ``None`` when there is nothing to say.

    ``now`` is rounded down to the hour: the hourly window is the full hour
    that just ended, so two runs in one hour describe the same rows.
    """

    now = (now or timezone.now()).replace(minute=0, second=0, microsecond=0)
    from courses.services.certificate_health import certificate_warnings

    if digest is None:
        digest = now.hour == DIGEST_HOUR_UTC
    if digest:
        since = now - DIGEST_WINDOW
        counts = _window_counts(since, now)
    else:
        since = now - timedelta(hours=1)
        recent = _window_counts(since, now)
        earlier = _window_counts(since - QUIET_BEFORE, since)
        counts = {
            group: count
            for group, count in recent.items()
            if count >= NEW_INCIDENT_MIN and count > earlier.get(group, 0)
        }
    certificates = certificate_warnings(since, now, digest=digest)
    if not counts and not certificates:
        return None
    report = Report(since=since, until=now, digest=digest, counts=counts, certificates=certificates)
    for group in counts:
        if group.kind == "mail":
            report.details[group] = _mail_details(group, since, now)
        elif group.name.startswith(WORKER_STEP_PREFIX):
            report.details[group] = _worker_step_details(group, since, now)
    return report


def render(report: Report) -> tuple[str, str]:
    """``(subject, body)`` of the notice: plain text, counts and codes only."""

    mails = sum(count for group, count in report.counts.items() if group.kind == "mail")
    jobs = report.total - mails
    period = "24h digest" if report.digest else "new in the last hour"
    issues = f", {len(report.certificates)} certificate problems" if report.certificates else ""
    subject = (
        f"[datatalks.club] dead work: {mails} email deliveries, {jobs} jobs{issues} ({period})"
    )
    stamp = "%Y-%m-%d %H:%M"
    unsent = sum(
        count
        for group, count in report.counts.items()
        if group.kind == "mail" and group.state != "dead"
    )
    lines = [
        f"Window: {report.since.strftime(stamp)} to {report.until.strftime(stamp)} UTC",
        f"Dead email deliveries: {mails}",
        f"  of them never sent because their job died first: {unsent}",
        f"Dead durable jobs (other than mail delivery): {jobs}",
        "",
        "A dead row is never retried. Each line: count, kind, name, stored error.",
        "A mail line marked [left ...] is a delivery whose job is dead while the",
        "delivery itself was left ambiguous, retryable or pending: it will not be sent.",
        "",
    ]
    ordered = sorted(report.counts.items(), key=lambda item: (-item[1], item[0]))
    for group, count in ordered[:MAX_LINES]:
        left = f"  [left {group.state}, job dead]" if group.state != "dead" else ""
        lines.append(f"{count:>6}  {group.kind}  {group.name}  {group.error}{left}")
        for detail, detail_count in report.details.get(group, []):
            lines.append(f"            {detail_count} x {detail}")
    if len(ordered) > MAX_LINES:
        lines.append(f"... and {len(ordered) - MAX_LINES} more groups")
    if report.certificates:
        lines += ["", "Certificates:"]
        lines += [f"  {warning}" for warning in report.certificates]
    lines += [
        "",
        "Sent by the production host through SES, not through Relay.",
        "Rows: Studio delivery views, or manage.py transactional_dead_deliveries.",
        "Runbook: _docs/runbooks/dead-work-alert.md",
    ]
    return subject, "\n".join(lines) + "\n"


def prune_failures(now: datetime | None = None) -> int:
    """Drop stored Relay answers older than ``FAILURE_RETENTION``."""

    from core.models import RelayRequestFailure

    cutoff = (now or timezone.now()) - FAILURE_RETENTION
    deleted, _ = RelayRequestFailure.objects.filter(created_at__lt=cutoff).delete()
    return deleted
