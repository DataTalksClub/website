"""Import historical course registrations from Mailchimp exports into ``CourseRegistration``.

Historical Zoomcamp cohorts (2021–2026) collected registrations in Mailchimp
before CMP / website registration campaigns existed. This service restores
those opted-in registration records into ``courses.models.CourseRegistration``
so every cohort carries its real registration history:

* Reads all available status CSVs in the Mailchimp export directory
  (``*_subscribed.csv``, ``*_unsubscribed.csv``, ``*_cleaned.csv``) so people
  who registered for a past cohort and later unsubscribed from the newsletter
  are still counted as historical registrants for that cohort.
* Maps reviewed Mailchimp course tags (:data:`TAG_COHORT_MAP`) to existing
  ``Cohort`` rows — never creates a ``Cohort`` or ``Course``.
* Creates or reuses an inactive historical ``RegistrationCampaign`` per cohort
  (``slug=f"historical-{cohort.slug}"``, ``is_active=False``,
  ``current_course=None``, ``exclude_from_suggestions=True``) so historical
  rows satisfy ``CourseRegistration``'s ``(campaign, email_normalized)`` unique
  constraint without colliding with active registration campaigns or affecting
  open registration forms.
* Deduplicates by normalized email per cohort across all CSVs and skips any
  email that already has a ``CourseRegistration`` row for that cohort under any
  campaign.
* Preserves original registration timestamps (earliest valid timestamp among
  ``timestamp_signup`` / ``timestamp_opt`` / ``last_changed`` or legacy
  ``OPTIN_TIME`` / ``CONFIRM_TIME`` / ``LAST_CHANGED``).
* Tags every imported row with ``batch_tag`` in ``CourseRegistration.source``
  so the entire batch can be rolled back cleanly with a single filtered delete.
* Never prints or logs personal email addresses.
"""

from __future__ import annotations

import csv
import io
import json
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.identity_values import normalize_account_email
from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from courses.services.mailchimp_course_tag_import import TAG_COHORT_MAP

__all__ = [
    "DEFAULT_BATCH_TAG",
    "HISTORICAL_CAMPAIGN_PREFIX",
    "HistoricalRegistrationImportError",
    "HistoricalRegistrationImportReport",
    "TAG_COHORT_MAP",
    "import_historical_course_registrations",
    "parse_mailchimp_export_tags",
]

DEFAULT_BATCH_TAG = "mc-20261126"
HISTORICAL_CAMPAIGN_PREFIX = "historical-"
_BULK_BATCH_SIZE = 2000


class HistoricalRegistrationImportError(RuntimeError):
    """Fail-closed refusal that never includes personal data."""


@dataclass(frozen=True, slots=True)
class _SourceRecord:
    email_normalized: str
    name: str
    created_at: datetime | None
    accepted_newsletter: bool


@dataclass(frozen=True, slots=True)
class HistoricalRegistrationImportReport:
    batch_tag: str
    files_read: tuple[str, ...]
    source_rows: int
    rows_with_course_tag: int
    tags_missing_cohort: dict[str, int]
    cohorts: dict[str, dict[str, int]]
    registrations_created_total: int
    registrations_already_present_total: int
    applied: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_tag": self.batch_tag,
            "files_read": list(self.files_read),
            "source_rows": self.source_rows,
            "rows_with_course_tag": self.rows_with_course_tag,
            "tags_missing_cohort": dict(self.tags_missing_cohort),
            "cohorts": {k: dict(v) for k, v in sorted(self.cohorts.items())},
            "registrations_created_total": self.registrations_created_total,
            "registrations_already_present_total": self.registrations_already_present_total,
            "applied": self.applied,
        }


def parse_mailchimp_export_tags(raw: str | None) -> tuple[str, ...]:
    """Parse Mailchimp tags from either JSON object/string arrays or quoted CSV strings."""

    if not raw:
        return ()
    text = raw.strip()
    if not text:
        return ()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            out: list[str] = []
            for item in parsed:
                if isinstance(item, dict):
                    name = item.get("name")
                    if isinstance(name, str) and name.strip():
                        out.append(name.strip())
                elif isinstance(item, str) and item.strip():
                    out.append(item.strip())
            return tuple(dict.fromkeys(out))
    out = []
    for parsed_row in csv.reader([text]):
        for piece in parsed_row:
            cleaned = piece.strip().strip('"').strip()
            if cleaned:
                out.append(cleaned)
    return tuple(dict.fromkeys(out))


def _parse_timestamp(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    dt = parse_datetime(text)
    if dt is None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=UTC)
    return dt


def _earliest_timestamp(row: Mapping[str, str]) -> datetime | None:
    candidates: list[datetime] = []
    for col in (
        "timestamp_signup",
        "timestamp_opt",
        "last_changed",
        "OPTIN_TIME",
        "CONFIRM_TIME",
        "LAST_CHANGED",
    ):
        dt = _parse_timestamp(row.get(col))
        if dt is not None:
            candidates.append(dt)
    return min(candidates) if candidates else None


def _extract_email(row: Mapping[str, str]) -> str | None:
    raw = row.get("email_address") or row.get("Email Address") or row.get("email")
    return normalize_account_email(raw)


def _extract_tags(row: Mapping[str, str]) -> tuple[str, ...]:
    raw = row.get("tags") if "tags" in row else row.get("TAGS")
    return parse_mailchimp_export_tags(raw)


def _extract_name(row: Mapping[str, str]) -> str:
    raw = (
        row.get("merge_NAME") or row.get("NAME") or row.get("First Name") or row.get("FNAME") or ""
    ).strip()
    return raw[:255]


@dataclass(frozen=True, slots=True)
class _CsvSource:
    display_name: str
    is_subscribed_file: bool
    path: Path
    zip_member: str | None = None

    @contextmanager
    def open_text(self) -> Iterator[TextIO]:
        if self.zip_member is None:
            with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
                yield handle
            return
        with zipfile.ZipFile(self.path) as archive:
            with archive.open(self.zip_member, "r") as raw:
                with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as handle:
                    yield handle


def _is_subscribed_name(name: str) -> bool:
    lowered = name.lower()
    return "subscribed" in lowered and "unsubscribed" not in lowered


def _resolve_csv_sources(export_dir: Path) -> tuple[_CsvSource, ...]:
    if not export_dir.exists() or not export_dir.is_dir():
        raise HistoricalRegistrationImportError("export-dir-not-found")
    csv_files = sorted(
        p for p in export_dir.iterdir() if p.is_file() and p.suffix.lower() == ".csv"
    )
    if csv_files:
        sources = [
            _CsvSource(
                display_name=p.name,
                is_subscribed_file=_is_subscribed_name(p.name),
                path=p,
            )
            for p in csv_files
        ]
    else:
        sources = []
        zip_files = sorted(
            p for p in export_dir.iterdir() if p.is_file() and p.suffix.lower() == ".zip"
        )
        for zp in zip_files:
            with zipfile.ZipFile(zp) as archive:
                for member in sorted(archive.namelist()):
                    if member.endswith("/") or not member.lower().endswith(".csv"):
                        continue
                    sources.append(
                        _CsvSource(
                            display_name=f"{zp.name}:{member}",
                            is_subscribed_file=_is_subscribed_name(member),
                            path=zp,
                            zip_member=member,
                        )
                    )
    if not sources:
        raise HistoricalRegistrationImportError("export-dir-has-no-csv-files")
    # Process subscribed first so accepted_newsletter=True wins on ties.
    sources.sort(key=lambda src: (0 if src.is_subscribed_file else 1, src.display_name))
    return tuple(sources)


def _historical_campaign_slug(cohort: Cohort) -> str:
    slug = f"{HISTORICAL_CAMPAIGN_PREFIX}{cohort.slug}"
    if len(slug) > 50:
        raise HistoricalRegistrationImportError(f"historical-campaign-slug-too-long:{cohort.slug}")
    return slug


def _merge_record(existing: _SourceRecord | None, incoming: _SourceRecord) -> _SourceRecord:
    if existing is None:
        return incoming
    if existing.created_at is None:
        created_at = incoming.created_at
    elif incoming.created_at is None:
        created_at = existing.created_at
    else:
        created_at = min(existing.created_at, incoming.created_at)
    return _SourceRecord(
        email_normalized=existing.email_normalized,
        name=existing.name or incoming.name,
        created_at=created_at,
        accepted_newsletter=existing.accepted_newsletter or incoming.accepted_newsletter,
    )


def import_historical_course_registrations(
    *,
    export_dir: Path,
    batch_tag: str = DEFAULT_BATCH_TAG,
    apply: bool = True,
    cohort_slugs: Iterable[str] | None = None,
) -> HistoricalRegistrationImportReport:
    """Restore historical Mailchimp course registrations into ``CourseRegistration``."""

    batch_tag = batch_tag.strip()
    if not batch_tag or len(batch_tag) > 32:
        raise HistoricalRegistrationImportError("invalid-batch-tag")

    csv_sources = _resolve_csv_sources(export_dir)
    only_cohorts = set(cohort_slugs) if cohort_slugs else None

    cohort_by_key: dict[tuple[str, int], Cohort | None] = {}
    for family_slug, year in set(TAG_COHORT_MAP.values()):
        cohort = (
            Cohort.objects.select_related("course")
            .filter(course__slug=family_slug, year=year)
            .order_by("pk")
            .first()
        )
        if cohort is not None and only_cohorts is not None and cohort.slug not in only_cohorts:
            cohort = None
        cohort_by_key[(family_slug, year)] = cohort

    per_cohort_records: dict[Cohort, dict[str, _SourceRecord]] = {}
    tags_missing_cohort: dict[str, int] = {}
    source_rows = 0
    rows_with_course_tag = 0

    for csv_source in csv_sources:
        is_subscribed_file = csv_source.is_subscribed_file
        with csv_source.open_text() as handle:
            reader = csv.DictReader(handle)
            fieldnames = set(reader.fieldnames or ())
            if not (fieldnames & {"email_address", "Email Address", "email"}):
                raise HistoricalRegistrationImportError("source-missing-email-column")
            if not (fieldnames & {"tags", "TAGS"}):
                raise HistoricalRegistrationImportError("source-missing-tags-column")
            for row in reader:
                source_rows += 1
                tags = _extract_tags(row)
                matched_tags = tuple(tag for tag in tags if tag in TAG_COHORT_MAP)
                if not matched_tags:
                    continue
                email = _extract_email(row)
                if email is None:
                    continue
                rows_with_course_tag += 1
                status_val = (row.get("status") or "").strip().lower()
                accepted_newsletter = (
                    status_val == "subscribed" if status_val else is_subscribed_file
                )
                record = _SourceRecord(
                    email_normalized=email,
                    name=_extract_name(row),
                    created_at=_earliest_timestamp(row),
                    accepted_newsletter=accepted_newsletter,
                )
                seen_cohorts: set[int] = set()
                for tag in matched_tags:
                    key = TAG_COHORT_MAP[tag]
                    cohort = cohort_by_key.get(key)
                    if cohort is None:
                        if only_cohorts is None:
                            tags_missing_cohort[tag] = tags_missing_cohort.get(tag, 0) + 1
                        continue
                    if cohort.pk in seen_cohorts:
                        continue
                    seen_cohorts.add(cohort.pk)
                    bucket = per_cohort_records.setdefault(cohort, {})
                    bucket[email] = _merge_record(bucket.get(email), record)

    cohorts_report: dict[str, dict[str, int]] = {}
    created_total = 0
    already_present_total = 0

    for cohort in sorted(per_cohort_records, key=lambda c: c.slug):
        records = per_cohort_records[cohort]
        campaign_slug = _historical_campaign_slug(cohort)
        existing_for_cohort = set(
            CourseRegistration.objects.filter(course=cohort).values_list(
                "email_normalized", flat=True
            )
        )
        existing_campaign = RegistrationCampaign.objects.filter(slug=campaign_slug).first()
        if existing_campaign is not None:
            existing_for_cohort.update(
                CourseRegistration.objects.filter(campaign=existing_campaign).values_list(
                    "email_normalized", flat=True
                )
            )

        to_create_records = [
            rec for email, rec in records.items() if email not in existing_for_cohort
        ]
        already_count = len(records) - len(to_create_records)
        created_count = len(to_create_records)

        if apply and to_create_records:
            with transaction.atomic():
                campaign, _ = RegistrationCampaign.objects.get_or_create(
                    slug=campaign_slug,
                    defaults={
                        "title": f"{cohort.title} (Historical)",
                        "edition_label": f"{cohort.year} cohort",
                        "current_course": None,
                        "is_active": False,
                        "exclude_from_suggestions": True,
                    },
                )
                now = timezone.now()
                objs = [
                    CourseRegistration(
                        campaign=campaign,
                        course=cohort,
                        email=rec.email_normalized,
                        email_normalized=rec.email_normalized,
                        name=rec.name,
                        country="",
                        region="",
                        role="",
                        accepted_newsletter=rec.accepted_newsletter,
                        email_confirmed=True,
                        email_confirmation_confirmed_at=rec.created_at,
                        status=CourseRegistration.Status.APPROVED,
                        source=batch_tag,
                    )
                    for rec in to_create_records
                ]
                CourseRegistration.objects.bulk_create(
                    objs,
                    batch_size=_BULK_BATCH_SIZE,
                    ignore_conflicts=True,
                )
                # A ``bulk_create`` sends no signal: the imported addresses'
                # email stamps move (most rows are email-keyed).
                from courses.services.learner_state import bump_learner_state

                bump_learner_state(emails=[rec.email_normalized for rec in to_create_records])
                # ``CourseRegistration.created_at`` has ``auto_now_add=True``,
                # which stamps ``now()`` during ``bulk_create``. Restore each
                # row's original timestamp right after creation.
                ts_by_email = {
                    rec.email_normalized: rec.created_at
                    for rec in to_create_records
                    if rec.created_at is not None and rec.created_at != now
                }
                if ts_by_email:
                    created_rows = list(
                        CourseRegistration.objects.filter(
                            campaign=campaign,
                            source=batch_tag,
                            email_normalized__in=list(ts_by_email.keys()),
                        ).only("id", "email_normalized", "created_at")
                    )
                    for row_obj in created_rows:
                        target_ts = ts_by_email.get(row_obj.email_normalized)
                        if target_ts is not None:
                            row_obj.created_at = target_ts
                    if created_rows:
                        CourseRegistration.objects.bulk_update(
                            created_rows,
                            ["created_at"],
                            batch_size=_BULK_BATCH_SIZE,
                        )

        cohorts_report[cohort.slug] = {
            "source_unique": len(records),
            "already_present": already_count,
            "created": created_count,
        }
        created_total += created_count
        already_present_total += already_count

    return HistoricalRegistrationImportReport(
        batch_tag=batch_tag,
        files_read=tuple(src.display_name for src in csv_sources),
        source_rows=source_rows,
        rows_with_course_tag=rows_with_course_tag,
        tags_missing_cohort=tags_missing_cohort,
        cohorts=cohorts_report,
        registrations_created_total=created_total,
        registrations_already_present_total=already_present_total,
        applied=apply,
    )
