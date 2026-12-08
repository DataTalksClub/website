"""Restore missing cohort certificate URLs from ``zoomcamp-scoring`` graduate CSVs.

Some 2024 cohorts (``de-zoomcamp-2024``, ``sma-zoomcamp-2024``) were imported
from CMP with ``certificate_url`` empty while ``zoomcamp-scoring`` carries the
authoritative ``graduates*.csv`` (``email,name,hash``) whose hosted PDFs live
at ``https://certificate.datatalks.club/{url_prefix}/{hash}.pdf``.

This service reconciles those rows against an existing ``Cohort``:
* Skips the ``zoomcamp-scoring`` Rick Astley smoke-test row.
* Deduplicates by normalized email within the CSV.
* Attaches to the learner's existing account (by ``identity__normalized_email``)
  or creates a real-email-backed learner account with an unusable password and
  an anonymous display name (never storing the real name on public leaderboards).
* Never overwrites an already-populated ``Enrollment.certificate_url``.
* Never prints or logs personal email addresses or real names.
"""

from __future__ import annotations

import csv
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from django.db import transaction

from accounts.identity_values import normalize_account_email
from courses.models import Cohort, Enrollment, User
from courses.random_names import generate_random_name

__all__ = [
    "CERTIFICATE_URL_TEMPLATE",
    "HistoricalCertificateImportError",
    "HistoricalCertificateImportReport",
    "import_historical_certificates",
]

CERTIFICATE_URL_TEMPLATE = "https://certificate.datatalks.club/{url_prefix}/{cert_hash}.pdf"
_NON_GRADUATE_NAMES = frozenset({"rick astley"})
_CERT_HASH_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
_USERNAME_SANITIZE_RE = re.compile(r"[^\w.@+-]")
_MAX_USERNAME_LENGTH = 150
_MAX_USERNAME_COLLISIONS = 100


class HistoricalCertificateImportError(RuntimeError):
    """Fail-closed refusal that never includes personal data."""


@dataclass(frozen=True, slots=True)
class HistoricalCertificateImportReport:
    cohort_slug: str
    csv_name: str
    url_prefix: str
    source_rows: int
    graduates_unique: int
    skipped_smoke_rows: int
    skipped_invalid_rows: int
    users_created: int
    enrollments_created: int
    certificates_set: int
    certificates_already_present: int
    applied: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "cohort_slug": self.cohort_slug,
            "csv_name": self.csv_name,
            "url_prefix": self.url_prefix,
            "source_rows": self.source_rows,
            "graduates_unique": self.graduates_unique,
            "skipped_smoke_rows": self.skipped_smoke_rows,
            "skipped_invalid_rows": self.skipped_invalid_rows,
            "users_created": self.users_created,
            "enrollments_created": self.enrollments_created,
            "certificates_set": self.certificates_set,
            "certificates_already_present": self.certificates_already_present,
            "applied": self.applied,
        }


def _unique_username(normalized_email: str) -> str:
    local_part = normalized_email.split("@", 1)[0]
    base = (_USERNAME_SANITIZE_RE.sub("_", local_part).strip("_") or "learner")[
        : _MAX_USERNAME_LENGTH - 6
    ]
    candidates = [base] + [
        f"{base[: _MAX_USERNAME_LENGTH - len(f'-{n}')]}-{n}"
        for n in range(1, _MAX_USERNAME_COLLISIONS + 1)
    ]
    digest = hashlib.sha1(normalized_email.encode("utf-8")).hexdigest()
    candidates.append(f"zc-hist-{digest}"[:_MAX_USERNAME_LENGTH])
    for candidate in candidates:
        if not User.objects.filter(username=candidate).exists():
            return candidate
    raise HistoricalCertificateImportError("username-unallocatable")


def import_historical_certificates(
    *,
    cohort_slug: str,
    csv_path: Path,
    url_prefix: str,
    apply: bool = True,
) -> HistoricalCertificateImportReport:
    """Restore missing ``Enrollment.certificate_url`` rows for one existing cohort."""

    cleaned_prefix = url_prefix.strip().strip("/")
    if not cleaned_prefix or ".." in cleaned_prefix:
        raise HistoricalCertificateImportError("invalid-url-prefix")
    if not csv_path.exists() or not csv_path.is_file():
        raise HistoricalCertificateImportError("csv-not-found")

    cohort = Cohort.objects.filter(slug=cohort_slug).first()
    if cohort is None:
        raise HistoricalCertificateImportError(f"cohort-not-found:{cohort_slug}")

    source_rows = 0
    skipped_smoke_rows = 0
    skipped_invalid_rows = 0
    graduates: dict[str, str] = {}

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = set(reader.fieldnames or ())
        if not {"email", "hash"}.issubset(fieldnames):
            raise HistoricalCertificateImportError("csv-missing-required-columns")
        for row in reader:
            source_rows += 1
            name = (row.get("name") or "").strip()
            if name.lower() in _NON_GRADUATE_NAMES:
                skipped_smoke_rows += 1
                continue
            email = normalize_account_email(row.get("email"))
            cert_hash = (row.get("hash") or "").strip()
            if email is None or "@" not in email or not _CERT_HASH_RE.match(cert_hash):
                skipped_invalid_rows += 1
                continue
            graduates.setdefault(
                email,
                CERTIFICATE_URL_TEMPLATE.format(url_prefix=cleaned_prefix, cert_hash=cert_hash),
            )

    existing_users_by_email: dict[str, Any] = {}
    if graduates:
        for user in (
            User.objects.filter(identity__normalized_email__in=list(graduates.keys()))
            .select_related("identity")
            .order_by("id")
        ):
            norm = user.identity.normalized_email
            if norm:
                existing_users_by_email.setdefault(norm, user)

    existing_enrollments_by_user_id: dict[int, Enrollment] = {}
    if existing_users_by_email:
        for enrollment in Enrollment.objects.filter(
            course=cohort,
            student_id__in=[u.pk for u in existing_users_by_email.values()],
        ):
            existing_enrollments_by_user_id[enrollment.student_id] = enrollment

    users_created = 0
    enrollments_created = 0
    certificates_set = 0
    certificates_already_present = 0

    def _apply_all() -> None:
        nonlocal users_created, enrollments_created, certificates_set, certificates_already_present
        for email, cert_url in graduates.items():
            user = existing_users_by_email.get(email)
            if user is None:
                users_created += 1
                if apply:
                    user = User(username=_unique_username(email), email=email)
                    user.set_unusable_password()
                    user.save()
                    existing_users_by_email[email] = user
            enrollment = existing_enrollments_by_user_id.get(user.pk) if user is not None else None
            if enrollment is None:
                enrollments_created += 1
                certificates_set += 1
                if apply and user is not None:
                    placeholder = generate_random_name()
                    enrollment = Enrollment.objects.create(
                        student=user,
                        course=cohort,
                        display_name=placeholder,
                        certificate_name=placeholder,
                        certificate_url=cert_url,
                    )
                    existing_enrollments_by_user_id[user.pk] = enrollment
            elif enrollment.certificate_url:
                certificates_already_present += 1
            else:
                certificates_set += 1
                if apply:
                    enrollment.certificate_url = cert_url
                    enrollment.save(update_fields=["certificate_url"])

    if apply:
        with transaction.atomic():
            _apply_all()
    else:
        _apply_all()

    return HistoricalCertificateImportReport(
        cohort_slug=cohort.slug,
        csv_name=csv_path.name,
        url_prefix=cleaned_prefix,
        source_rows=source_rows,
        graduates_unique=len(graduates),
        skipped_smoke_rows=skipped_smoke_rows,
        skipped_invalid_rows=skipped_invalid_rows,
        users_created=users_created,
        enrollments_created=enrollments_created,
        certificates_set=certificates_set,
        certificates_already_present=certificates_already_present,
        applied=apply,
    )
