"""What the operator must fix so that certificates keep being issued.

Read by the dead-work notice (``core.dead_work``), which the production host mails outside Relay.
A failing certificate is retried for ever and never becomes a dead job, so it is reported here.
Counts, cohort slugs, error codes and credential names only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from django.db.models import Count, Min

from courses.models.certificate import AutomatedCertificateIssue
from courses.models.cohort import Cohort, DeliveryMode
from courses.models.project import Project

#: Retries normally clear a renderer outage well within this time.
STUCK_AFTER = timedelta(hours=1)
SIGNER_LEAD = timedelta(days=21)
CREDENTIAL_LEAD = timedelta(days=14)
CREDENTIAL_SCOPE = "courses.certificate.issue"
CREDENTIAL_IDENTITY = "certificates-bot:"


def _stuck(since: datetime, until: datetime, *, digest: bool) -> list[str]:
    """Failing certificates: all of them in the digest, else those that just became stuck."""
    rows = AutomatedCertificateIssue.objects.filter(
        state=AutomatedCertificateIssue.State.FAILED, failing_since__lt=until - STUCK_AFTER
    )
    if not digest:
        rows = rows.filter(failing_since__gte=since - STUCK_AFTER)
    groups = (
        rows.values("enrollment__course__slug", "last_error")
        .annotate(n=Count("pk"), first=Min("failing_since"))
        .order_by("enrollment__course__slug", "last_error")
    )
    return [
        f"{group['n']} certificates of {group['enrollment__course__slug']} fail to issue "
        f"since {group['first']:%Y-%m-%d %H:%M} UTC: {group['last_error']}"
        for group in groups
    ]


def _without_signer(now: datetime) -> list[str]:
    closing = Project.objects.filter(
        peer_review_due_date__gte=now, peer_review_due_date__lt=now + SIGNER_LEAD
    )
    slugs = (
        Cohort.objects.filter(
            pk__in=closing.values("course_id"),
            delivery_mode=DeliveryMode.LIVE,
            course__certificate_template__isnull=False,
            certificate_signer__isnull=True,
        )
        .order_by("slug")
        .values_list("slug", flat=True)
    )
    return [
        f"{slug} closes a project within {SIGNER_LEAD.days} days and has no certificate signer: "
        f"dtc certificates signer {slug} --name ... --title ... --signature ..."
        for slug in slugs
    ]


def _expiring_credentials(now: datetime) -> list[str]:
    """The staff ``dtc`` token.  The worker issues without it; previews and manual fixes do not."""
    from management_auth.models import APICredential

    latest: dict[UUID, APICredential] = {}
    credentials = (
        APICredential.objects.select_related("principal")
        .filter(
            principal__is_active=True,
            principal__identity_snapshot__startswith=CREDENTIAL_IDENTITY,
            revoked_at__isnull=True,
            rotated_at__isnull=True,
        )
        .order_by("expires_at")
    )
    for credential in credentials:
        if CREDENTIAL_SCOPE in credential.scopes:
            latest[credential.principal_id] = credential
    return [
        f"API credential {credential.prefix} of {credential.principal.identity_snapshot} "
        f"{'expired' if credential.expires_at <= now else 'expires'} on "
        f"{credential.expires_at:%Y-%m-%d}: rotate it and store it in DataOps "
        "dtc-website.certificates"
        for credential in latest.values()
        if credential.expires_at < now + CREDENTIAL_LEAD
    ]


def certificate_warnings(since: datetime, until: datetime, *, digest: bool) -> list[str]:
    lines = _stuck(since, until, digest=digest)
    if digest:
        lines += _without_signer(until) + _expiring_credentials(until)
    return lines
