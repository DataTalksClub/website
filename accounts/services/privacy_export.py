"""Export one exact address's approved website records before erasure.

The export reuses the erasure plan, so it selects the same rows by the same
rules (exact subject, verified alias, linked account, guest and source records,
privileged or ambiguous identities refused). Only fields on the operator-approved
allowlist leave the database. Credentials, operational payloads and other
people's data are never selected; other addresses found in free text are
redacted. Every plan source that is not exported is reported as an exclusion,
and the sources this service cannot reach are reported as unsupported.

The returned ``export_token`` binds the export to the exact deletion selection
and to the exported content. Erasure refuses a token that no longer matches, so
an approval cannot cover rows or values that were never exported.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.core import signing
from django.db.models import F
from django.utils.crypto import constant_time_compare, salted_hmac

from accounts.identity_values import canonical_json
from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent

from .privacy_erasure import ErasureError, ErasurePlan, _plan, _rows

EXPORT_MAX_AGE = 24 * 60 * 60
_EXPORT_SALT = "dtc.privacy.export.v1"
_CONTENT_SALT = "dtc.privacy.export-content.v1"
REDACTED_EMAIL = "[redacted-other-address]"
_EMAIL_PATTERN = re.compile(r"[^\s@<>\"',;()\[\]]+@[^\s@<>\"',;()\[\]]+\.[^\s@<>\"',;()\[\]]+")

# Operator-approved recipient fields per source. ``alias=path`` reads a field of
# a related catalogue row (never another person). A field named like a
# credential is rejected by the contract test.
APPROVED_FIELDS: dict[str, tuple[str, ...]] = {
    "accounts.User": (
        "username",
        "first_name",
        "last_name",
        "email",
        "date_joined",
        "last_login",
        "is_active",
        "preferred_timezone",
        "email_submission_confirmations",
        "email_deadline_reminders",
        "email_course_updates",
        "newsletter_subscribed",
        "newsletter_preference_changed_at",
        "newsletter_consent_version",
        "newsletter_consent_source",
        "newsletter_consented_at",
    ),
    "account.EmailAddress": ("email", "verified", "primary"),
    "core.PendingNewsletterSignup": ("normalized_email", "page", "queued_at"),
    "academy.AcademySignup": (
        "kind",
        "program",
        "session",
        "original_email",
        "name",
        "payment_plan",
        "status",
        "academy_optin",
        "pdf_lang",
        "answers",
        "browser_lang",
        "consent_version",
        "confirmed_at",
        "created_at",
    ),
    "accounts.CourseInterestSignup": (
        "normalized_email",
        "course_slug",
        "download_slug",
        "contact_details",
        "newsletter_consent",
        "consent_version",
        "confirmed_at",
        "outcome",
        "created_at",
    ),
    "onboarding.PendingIntent": (
        "action",
        "context",
        "answers",
        "entrance",
        "newsletter_consent",
        "consented_at",
        "email",
        "verified_at",
        "completed_at",
        "created_at",
    ),
    "courses.PendingCourseRegistration": (
        "campaign_slug=campaign__slug",
        "email",
        "payload",
        "completed_at",
        "created_at",
    ),
    "courses.CourseRegistration": (
        "campaign_slug=campaign__slug",
        "email",
        "name",
        "company_name",
        "country",
        "region",
        "ukraine_region",
        "role",
        "experience",
        "years_experience",
        "motivation",
        "linkedin_url",
        "github_url",
        "prereq_python",
        "prereq_docker",
        "prereq_http_apis",
        "prereq_cli",
        "comment",
        "accepted_newsletter",
        "accepted_nebius_sharing",
        "email_confirmed",
        "status",
        "source",
        "created_at",
    ),
    "cb_coursework.CourseRegistration": (
        "campaign_slug=campaign__slug",
        "email",
        "name",
        "company_name",
        "country",
        "region",
        "role",
        "comment",
        "accepted_newsletter",
        "created_at",
    ),
    "events.EventRegistration": (
        "event_slug=event__slug",
        "original_email",
        "display_name",
        "timezone",
        "status",
        "created_at",
        "verified_at",
        "cancelled_at",
        "attended_at",
        "joined_at",
        "privacy_notice_version",
        "privacy_acknowledged_at",
        "newsletter_consent",
        "newsletter_consent_version",
        "newsletter_consent_source",
        "newsletter_consented_at",
    ),
    "event_registrants.EventRegistrantIdentity": ("normalized_email", "created_at"),
    "event_registrants.EventRegistration": (
        "event_slug=event__slug",
        "provider",
        "status",
        "registered_at",
        "created_at",
    ),
    "event_registrants.EventRegistrantInterestSignal": ("category", "source", "created_at"),
    "events.EventAudienceInvitation": (
        "event_slug=event__slug",
        "audience_label",
        "recipient_email",
        "status",
        "created_at",
    ),
    "events.EventReminder": ("interval", "scheduled_for", "status", "completed_at"),
    "events.EventFeedback": ("rating", "comment", "would_change", "created_at"),
    "events.SeriesRegistration": ("series_slug=series__slug", "registered_at"),
    "cb_mail.ServiceAnnouncementRecipient": ("recipient_email", "status", "created_at"),
    "cb_mail.EmailDelivery": (
        "purpose",
        "category",
        "template_key",
        "recipient_email",
        "state",
        "created_at",
    ),
    "surveys.SurveyResponse": (
        "answers",
        "submitted_at",
        "contact_email",
        "contact_purpose",
        "respondent_name",
        "newsletter_requested",
        "certificate_requested",
        "certificate_name",
    ),
    "courses.LearnerProfile": (
        "role",
        "certificate_name",
        "country",
        "region",
        "registration_role",
        "github_url",
        "linkedin_url",
        "personal_website_url",
        "x_url",
        "about_me",
        "company_name",
        "years_experience",
        "profile_confirmed_at",
    ),
    "courses.Enrollment": (
        "course_slug=course__slug",
        "enrollment_date",
        "display_name",
        "display_on_leaderboard",
        "display_public_profile",
        "certificate_name",
        "total_score",
        "certificate_url",
        "disable_learning_in_public",
    ),
    "cb_curriculum.Enrollment": (
        "cohort_slug=cohort__slug",
        "enrolled_at",
        "unenrolled_at",
        "source",
        "display_name",
        "display_on_leaderboard",
        "display_public_profile",
        "certificate_name",
        "total_score",
        "certificate_url",
        "disable_learning_in_public",
    ),
    "courses.Submission": (
        "homework_slug=homework__slug",
        "homework_link",
        "learning_in_public_links",
        "time_spent_lectures",
        "time_spent_homework",
        "problems_comments",
        "faq_contribution",
        "faq_contribution_url",
        "submitted_at",
        "questions_score",
        "faq_score",
        "learning_in_public_score",
        "total_score",
    ),
    "courses.ProjectSubmission": (
        "project_slug=project__slug",
        "github_link",
        "commit_id",
        "description",
        "learning_in_public_links",
        "faq_contribution",
        "faq_contribution_url",
        "time_spent",
        "problems_comments",
        "submitted_at",
        "project_score",
        "project_faq_score",
        "project_learning_in_public_score",
        "peer_review_score",
        "peer_review_learning_in_public_score",
        "total_score",
        "passed",
    ),
    "cb_coursework.Submission": (
        "homework_slug=homework__slug",
        "homework_link",
        "learning_in_public_links",
        "time_spent_lectures",
        "time_spent_homework",
        "problems_comments",
        "faq_contribution",
        "faq_contribution_url",
        "submitted_at",
        "questions_score",
        "faq_score",
        "learning_in_public_score",
        "total_score",
    ),
    "cb_coursework.ProjectSubmission": (
        "project_slug=project__slug",
        "github_link",
        "commit_id",
        "learning_in_public_links",
        "faq_contribution",
        "faq_contribution_url",
        "time_spent",
        "problems_comments",
        "submitted_at",
        "project_score",
        "project_faq_score",
        "project_learning_in_public_score",
        "peer_review_score",
        "peer_review_learning_in_public_score",
        "total_score",
        "passed",
    ),
    "socialaccount.SocialAccount": ("provider", "uid", "last_login", "date_joined"),
    "accounts.ResourceDownload": (
        "download_slug",
        "created_at",
        "last_downloaded_at",
        "download_count",
    ),
    "partners.PartnerRedemption": ("email_domain", "created_at"),
    "slack_access.Application": (
        "state",
        "approved_at",
        "joined_at",
        "vouch_profile_consented_at",
        "vouch_display_name",
        "vouch_bio",
        "created_at",
    ),
    "slack_access.RulesAcknowledgement": ("acknowledged_at", "documents"),
    "courses.LeaderboardComplaint": ("issue_type", "description", "resolved", "created_at"),
    "cb_coursework.LeaderboardComplaint": ("issue_type", "description", "resolved", "created_at"),
    "courses.AutomatedCertificateIssue": ("certificate_url",),
    "cb_curriculum.Certificate": ("url", "issued_at"),
}

# Plan sources that are selected for erasure but not handed over, with the reason.
EXCLUDED_SOURCES: dict[str, str] = {
    "sessions.Session": "sign-in session credential",
    "accounts.UserSession": "sign-in session credential",
    "cb_jobs.JobIntent": "queued mail or job data (operational, may name other people)",
    "accounts_ext.AccountIdentityAlias": "internal identity-merge mapping",
    "accounts.CmpLearnerClaim": "internal import mapping to the retained CMP database",
    "courses.CmpHistoryClaim": "internal import mapping to the retained CMP database",
    "courses.EmailVerification": "internal address-verification bookkeeping",
    "courses.RegistrationClaim": "internal registration-claim bookkeeping",
    "courses.AnnouncementDelivery": "delivery bookkeeping for a broadcast",
    "cb_coursework.ProjectResultsNotificationRecipient": "delivery bookkeeping for a broadcast",
    "cb_mail.SequenceEnrollment": "delivery bookkeeping for an email sequence",
    "cb_mail.SequenceStep": "delivery bookkeeping for an email sequence",
    "slack_access.JoinFlowAppeal": "staff moderation decisions about the person",
}

# Sources the website database export cannot reach. Reported on every export.
UNSUPPORTED_SOURCES: tuple[dict[str, str], ...] = (
    {"source": "cmp_database", "reason": "retained legacy CMP database; no approved export"},
    {"source": "dynamodb_archive", "reason": "retained archive; operator handles separately"},
    {"source": "certificate_files", "reason": "object storage files; only references exported"},
    {"source": "newsletter_provider", "reason": "external processor copy (Relay, delivery data)"},
    {"source": "slack_workspace", "reason": "Slack moderation archives and messages"},
    {"source": "security_audit_log", "reason": "retained security evidence, not recipient data"},
    {"source": "backups", "reason": "database and shutdown dumps"},
    {"source": "public_editorial_content", "reason": "records with no account or email link"},
)


def _scalar(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (UUID, Decimal, timedelta)):
        return str(value)
    return value


def _redact_other_addresses(value: Any, own: set[str], others: list[int]) -> Any:
    """Replace addresses outside ``own`` in strings, recursing into JSON."""
    if isinstance(value, str):

        def swap(match: re.Match[str]) -> str:
            if match.group(0).lower() in own:
                return match.group(0)
            others[0] += 1
            return REDACTED_EMAIL

        return _EMAIL_PATTERN.sub(swap, value)
    if isinstance(value, dict):
        return {str(k): _redact_other_addresses(v, own, others) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_other_addresses(v, own, others) for v in value]
    return _scalar(value)


def _export_rows(label: str, ids: list[Any]) -> list[dict]:
    plain = [spec for spec in APPROVED_FIELDS[label] if "=" not in spec]
    specs = [spec.partition("=") for spec in APPROVED_FIELDS[label] if "=" in spec]
    related = {alias: F(path) for alias, _, path in specs}
    return list(_rows(label).filter(pk__in=ids).order_by("pk").values(*plain, **related))


def _own_addresses(email: str, raw: dict[str, list[dict]]) -> set[str]:
    """The requester's address plus every address stored in the person's own
    address columns (aliases, registration addresses). Text elsewhere that names
    any other address belongs to someone else."""
    own = {email}
    for rows in raw.values():
        for row in rows:
            for field, value in row.items():
                if "email" in field and isinstance(value, str):
                    own.add(value.strip().lower())
    return own


def build_export(plan: ErasurePlan, email: str) -> dict[str, Any]:
    """Return the approved records, exclusions and unsupported sources for a plan."""
    raw: dict[str, list[dict]] = {}
    exclusions: list[dict[str, Any]] = []
    for label, ids in sorted(plan.rows.items()):
        if not ids:
            continue
        if label in APPROVED_FIELDS:
            raw[label] = _export_rows(label, ids)
        else:
            exclusions.append(
                {
                    "source": label,
                    "count": len(ids),
                    "reason": EXCLUDED_SOURCES.get(label, "not on the approved export list"),
                }
            )
    own = _own_addresses(email, raw)
    others = [0]
    sources = {
        label: [
            {k: _redact_other_addresses(v, own, others) for k, v in row.items()} for row in rows
        ]
        for label, rows in raw.items()
    }
    return {
        "scope": "website_database",
        "counts": {label: len(rows) for label, rows in sources.items()},
        "records": sources,
        "exclusions": exclusions,
        "unsupported_sources": list(UNSUPPORTED_SOURCES),
        "redactions": {
            "other_addresses_in_text": others[0],
            "credentials": "never selected",
            "third_party_records": "never selected; other addresses in text replaced",
        },
    }


def _content_digest(export: dict[str, Any]) -> str:
    return salted_hmac(_CONTENT_SALT, canonical_json(export), algorithm="sha256").hexdigest()


def export_recipient(*, email: str, context: AuditWriteContext) -> dict[str, Any]:
    plan = _plan(email)
    export = build_export(plan, email)
    token = signing.dumps(
        {
            "selection": plan.fingerprint(email, str(context.api_principal_id)),
            "content": _content_digest(export),
        },
        salt=_EXPORT_SALT,
    )
    record_audit_event(
        action="privacy.export.create",
        target_type="privacy.website-records",
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=context,
        metadata={"record_counts": export["counts"], "exclusions": len(export["exclusions"])},
    )
    return {**export, "export_token": token}


def require_matching_export(plan: ErasurePlan, email: str, token: str, principal_id: str) -> None:
    """Refuse erasure unless ``token`` exported exactly this selection and content."""
    try:
        bound = signing.loads(token, salt=_EXPORT_SALT, max_age=EXPORT_MAX_AGE)
    except signing.BadSignature:
        raise ErasureError(
            "export_required", "Export this person's records before erasing them."
        ) from None
    if not isinstance(bound, dict):
        raise ErasureError("export_required", "Export this person's records before erasing them.")
    selection = bound.get("selection")
    content = bound.get("content")
    if (
        not isinstance(selection, str)
        or not isinstance(content, str)
        or not constant_time_compare(selection, plan.fingerprint(email, principal_id))
        or not constant_time_compare(content, _content_digest(build_export(plan, email)))
    ):
        raise ErasureError("stale_export", "The records changed since the export. Export again.")
