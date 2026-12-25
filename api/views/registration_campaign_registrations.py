import csv
import io
import json

from django.db import transaction
from django.db.models import Count, Q

from api.safety import error_response
from api.views.registration_campaign_serializers import (
    REGISTRATION_EXPORT_FIELDS,
    campaign_to_dict,
    registration_export_row,
    registration_to_dict,
)
from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from core.security import neutralize_csv_formula
from courses.models.cohort import Cohort, CourseRegistration
from courses.services.self_paced import reopen_registration


def registration_export_payload(campaign, params):
    consented_only = params.get("consented_only", "false")
    partner_ready = params.get("partner_ready", "false")
    fmt = params.get("format", "json")
    if (
        consented_only not in {"true", "false"}
        or partner_ready not in {"true", "false"}
        or fmt not in {"csv", "json"}
    ):
        return None, error_response(
            "Invalid registration export options.", "invalid_export_options"
        )
    if partner_ready == "true" and consented_only != "true":
        return None, error_response(
            "Partner-ready exports require consented_only=true.", "invalid_export_options"
        )

    registrations = campaign.registrations.all()
    if params.get("view") == "export-counts":
        groups = (
            registrations.order_by()
            .values("status")
            .annotate(
                total=Count("pk"), consented=Count("pk", filter=Q(accepted_nebius_sharing=True))
            )
        )
        by_status = {status.value: 0 for status in CourseRegistration.Status}
        consented = 0
        for group in groups:
            by_status[group["status"]] = group["total"]
            consented += group["consented"]
        return {
            "total": sum(by_status.values()),
            "consented": consented,
            "by_status": dict(sorted(by_status.items())),
        }, None

    if params.get("confirmed") != "true":
        return None, error_response("Confirm registration export first.", "export_not_confirmed")
    if consented_only == "true":
        registrations = registrations.filter(accepted_nebius_sharing=True)
    rows = [
        registration_export_row(registration, partner_ready=partner_ready == "true")
        for registration in registrations.order_by("pk").iterator()
    ]
    if fmt == "csv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(REGISTRATION_EXPORT_FIELDS)
        for row in rows:
            writer.writerow(neutralize_csv_formula(value) for value in row.values())
        content = stream.getvalue()
    else:
        content = json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    return {"content": content, "count": len(rows)}, None


def registration_campaign_registrations_payload(campaign, params):
    registrations = filtered_registrations(campaign, params)
    stats = registration_campaign_stats(campaign)
    limit, err = registration_limit(params)
    if err:
        return None, err

    payload = registration_list_payload(campaign, registrations, stats, limit)
    return payload, None


def filtered_registrations(campaign, params):
    registrations = CourseRegistration.objects.filter(campaign=campaign).select_related(
        "campaign", "course"
    )
    search_query = params.get("q", "")
    registrations = apply_registration_search(
        registrations,
        search_query,
    )
    return apply_registration_exact_filters(registrations, params)


def apply_registration_search(queryset, search):
    search = search.strip()
    if not search:
        return queryset

    return queryset.filter(Q(email_normalized__icontains=search) | Q(name__icontains=search))


def apply_registration_exact_filters(queryset, params):
    for field in ("role", "country", "region"):
        value = params.get(field, "").strip()
        if value:
            queryset = queryset.filter(**{field: value})
    return queryset


def registration_campaign_stats(campaign):
    stats_base = CourseRegistration.objects.filter(campaign=campaign)
    total = stats_base.count()
    by_role = count_by(stats_base, "role")
    by_country = count_by(stats_base, "country")
    by_region = count_by(stats_base, "region")
    by_company = count_by_company(stats_base)
    return {
        "total": total,
        "by_role": by_role,
        "by_country": by_country,
        "by_region": by_region,
        "by_company": by_company,
    }


def count_by(queryset, field):
    counts = []
    group_count = Count("id")
    grouped_values = (
        queryset.values(field)
        .annotate(count=group_count)
        .order_by(
            "-count",
            field,
        )
    )
    for item in grouped_values:
        count_record = {"value": item[field] or "", "count": item["count"]}
        counts.append(count_record)
    return counts


def count_by_company(queryset):
    # Response-only Python str.strip(), not SQL TRIM: every leading or
    # trailing character str.strip() removes shares a bucket. Case and
    # internal whitespace stay as stored. NULL matches count_by's "".
    counts_by_company = {}
    company_names = queryset.values_list("company_name", flat=True).iterator()
    for company_name in company_names:
        key = "" if company_name is None else company_name.strip()
        counts_by_company[key] = counts_by_company.get(key, 0) + 1
    buckets = [{"value": company, "count": count} for company, count in counts_by_company.items()]
    buckets.sort(key=lambda bucket: (-bucket["count"], bucket["value"]))
    return buckets


def registration_limit(params):
    try:
        raw_limit = params.get("limit", 100)
        limit = int(raw_limit)
        capped_limit = min(limit, 500)
        return capped_limit, None
    except ValueError:
        error = error_response(
            "limit must be an integer",
            "invalid_limit",
            details={"field": "limit"},
        )
        return None, error


def registration_list_payload(campaign, registrations, stats, limit):
    registration_records = []
    ordered_registrations = registrations.order_by("-created_at")[:limit]
    for registration in ordered_registrations:
        registration_record = registration_to_dict(registration)
        registration_records.append(registration_record)

    campaign_data = campaign_to_dict(campaign)
    return {
        "campaign": campaign_data,
        "stats": stats,
        "registrations": registration_records,
    }


_WAITLIST_MOVE_FIELDS = frozenset({"from_cohort", "emails", "rollover", "dry_run"})


def move_registrations_to_waitlist(campaign, data, *, actor_ref, actor_id):
    """Move existing cohort registrations on ``campaign`` onto the next-cohort waitlist."""

    unknown = sorted(set(data) - _WAITLIST_MOVE_FIELDS)
    if unknown:
        return None, error_response(
            f"Unknown field: {unknown[0]}",
            "invalid_field",
            details={"field": unknown[0]},
        )

    if campaign.current_course_id is not None:
        return None, error_response(
            "Stop registration for the current cohort before moving registrations "
            "to the next cohort waitlist.",
            "campaign_has_active_cohort",
            details={"current_course": campaign.current_course.slug},
        )

    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return None, error_response("dry_run must be a boolean", "invalid_field")

    rollover = data.get("rollover", True)
    if not isinstance(rollover, bool):
        return None, error_response("rollover must be a boolean", "invalid_field")

    from_cohort_slug = data.get("from_cohort")
    from_cohort = None
    if from_cohort_slug not in (None, ""):
        if not isinstance(from_cohort_slug, str):
            return None, error_response("from_cohort must be a string", "invalid_field")
        from_cohort = Cohort.objects.filter(slug=from_cohort_slug.strip()).first()
        if from_cohort is None:
            return None, error_response(
                f"Cohort '{from_cohort_slug}' not found",
                "cohort_not_found",
                status=404,
            )

    raw_emails = data.get("emails")
    normalized_emails = None
    if raw_emails is not None:
        if not isinstance(raw_emails, list) or any(not isinstance(e, str) for e in raw_emails):
            return None, error_response("emails must be a list of strings", "invalid_field")
        normalized_emails = sorted({e.strip().lower() for e in raw_emails if e.strip()})
        if not normalized_emails:
            return None, error_response("emails must not be empty", "invalid_field")

    qs = CourseRegistration.objects.filter(campaign=campaign).select_related("campaign", "course")
    if normalized_emails is not None:
        qs = qs.filter(email_normalized__in=normalized_emails)

    if from_cohort is not None:
        target_qs = qs.filter(course=from_cohort)
        already_waitlisted = (
            qs.filter(course__isnull=True).count() if normalized_emails is not None else 0
        )
    else:
        target_qs = qs.filter(course__isnull=False)
        already_waitlisted = qs.filter(course__isnull=True).count()

    rows = list(target_qs.order_by("id"))
    moved = len(rows)

    if not dry_run and rows:
        with transaction.atomic():
            for reg in rows:
                reopen_registration(reg, rollover=rollover)
                reg.save(
                    update_fields=["course", "rollover", "rolled_over_at", "status", "updated_at"]
                )
            email_count = len(normalized_emails) if normalized_emails is not None else None
            record_audit_event(
                action="courses.registration_campaign.registrations_moved_to_waitlist",
                target_type="courses.registration_campaign",
                target_label=campaign.slug,
                outcome=AuditEvent.Outcome.SUCCEEDED,
                context=AuditWriteContext(actor_id=actor_id, actor_ref=actor_ref),
                changes={"moved": moved, "rollover": rollover},
                metadata={
                    "campaign_id": campaign.pk,
                    "from_cohort": from_cohort.slug if from_cohort else None,
                    "email_filter_count": email_count,
                },
            )

    return {
        "campaign": campaign.slug,
        "from_cohort": from_cohort.slug if from_cohort else None,
        "rollover": rollover,
        "dry_run": dry_run,
        "matched": moved,
        "moved": 0 if dry_run else moved,
        "already_waitlisted": already_waitlisted,
    }, None
