"""Plan and erase website records for one exact address on the primary."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.apps import apps
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.deletion import ProtectedError, RestrictedError
from django.utils.crypto import constant_time_compare, salted_hmac

from accounts.identity_values import canonical_json
from accounts.models import User
from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from courses.services.launch_validation import serialize_rows

PREVIEW_MAX_AGE = 15 * 60
_PREVIEW_SALT = "dtc.privacy.erasure-preview.v1"

# The order releases protected dependents before their parent rows. Direct email
# selectors take the normalized stored address used by the registration paths.
_EMAIL_RECORDS = (
    ("account.EmailAddress", "email__iexact", "user_id"),
    ("core.PendingNewsletterSignup", "normalized_email", None),
    ("academy.AcademySignup", "normalized_email", None),
    ("accounts.CourseInterestSignup", "normalized_email", None),
    ("onboarding.PendingIntent", "email_normalized", "user_id"),
    ("courses.PendingCourseRegistration", "email_normalized", "registration__user_id"),
    ("courses.RegistrationClaim", "email_normalized", "user_id"),
    ("courses.CourseRegistration", "email_normalized", "user_id"),
    ("cb_coursework.CourseRegistration", "email_normalized", "user_id"),
    ("events.EventRegistration", "normalized_email", "user_id"),
    ("event_registrants.EventRegistrantIdentity", "normalized_email", "account_id"),
    ("events.EventAudienceInvitation", "recipient_email__iexact", None),
    ("cb_mail.ServiceAnnouncementRecipient", "recipient_email__iexact", "user_id"),
    ("cb_mail.EmailDelivery", "recipient_email__iexact", "recipient_user_id"),
    ("surveys.SurveyResponse", "contact_email__iexact", "user_id"),
)

_ACCOUNT_RECORDS = (
    ("courses.LearnerProfile", "user_id"),
    ("courses.Enrollment", "student_id"),
    ("cb_curriculum.Enrollment", "user_id"),
    ("courses.Submission", "student_id"),
    ("courses.ProjectSubmission", "student_id"),
    ("cb_coursework.Submission", "student_id"),
    ("cb_coursework.ProjectSubmission", "student_id"),
    ("socialaccount.SocialAccount", "user_id"),
    ("accounts.ResourceDownload", "user_id"),
    ("accounts.UserSession", "user_id"),
    ("partners.PartnerRedemption", "user_id"),
    ("slack_access.Application", "user_id"),
    ("slack_access.RulesAcknowledgement", "user_id"),
    ("events.SeriesRegistration", "user_id"),
    ("courses.LeaderboardComplaint", "reporter_id"),
    ("cb_coursework.LeaderboardComplaint", "reporter_id"),
)

_JOB_TARGETS = (
    ("cb_mail.deliver", "delivery_id", "cb_mail.EmailDelivery"),
    ("accounts.newsletter_consent_contacts", "user_id", "accounts.User"),
    ("accounts.newsletter_consent_checked_contacts", "user_id", "accounts.User"),
    ("accounts.newsletter_opt_out_contacts", "user_id", "accounts.User"),
    ("onboarding.send-followup", "intent_id", "onboarding.PendingIntent"),
    ("accounts.course_interest_contacts", "signup_id", "accounts.CourseInterestSignup"),
    ("core.newsletter.subscribe", "signup_id", "core.PendingNewsletterSignup"),
    ("courses.registration_created", "registration_id", "courses.CourseRegistration"),
    ("courses.registration_contacts", "registration_id", "courses.CourseRegistration"),
    ("courses.registration_confirmed", "registration_id", "courses.CourseRegistration"),
    ("courses.registration_confirmation_send", "registration_id", "courses.CourseRegistration"),
    ("event_registrants.newsletter_contacts", "registration_id", "events.EventRegistration"),
    ("event_registrants.registration_confirmed", "registration_id", "events.EventRegistration"),
    ("event_registrants.send_reminder", "reminder_id", "events.EventReminder"),
)


class ErasureError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def exact_email(value: object) -> str:
    email = value.strip().lower() if isinstance(value, str) else ""
    if len(email) > 254 or not re.fullmatch(r"[^\s*,;<>@]+@[^\s*,;<>@]+", email):
        raise ErasureError("invalid_email", "Supply one valid email address.", 400)
    try:
        validate_email(email)
    except ValidationError:
        raise ErasureError("invalid_email", "Supply one valid email address.", 400) from None
    return email


def _rows(label: str) -> QuerySet:
    return apps.get_model(label)._base_manager.using("default").all()


@dataclass
class ErasurePlan:
    lock: bool
    rows: dict[str, list[Any]]
    certificate_references: tuple[str, ...] = ()

    def select(self, label: str, criteria: Q) -> list[Any]:
        query = _rows(label).filter(criteria).order_by("pk")
        if self.lock:
            serialize_rows(query)
        ids = list(query.values_list("pk", flat=True))
        self.rows[label] = ids
        return ids

    def counts(self) -> dict[str, int]:
        return {label: len(ids) for label, ids in sorted(self.rows.items()) if ids}

    def fingerprint(self, email: str, principal_id: str) -> str:
        # The signed value contains no address or record identifiers. Key the
        # digest so neither email addresses nor small row sets can be guessed.
        evidence = canonical_json(
            {
                "email": email,
                "principal": principal_id,
                "rows": {label: [str(pk) for pk in ids] for label, ids in self.rows.items()},
                "certificates": self.certificate_references,
            }
        )
        return salted_hmac(_PREVIEW_SALT, evidence, algorithm="sha256").hexdigest()


def _subject(plan: ErasurePlan, email: str) -> list[int]:
    verified_ids = _rows("account.EmailAddress").filter(email__iexact=email, verified=True)
    users = plan.select(
        "accounts.User",
        Q(email__iexact=email) | Q(pk__in=verified_ids.values("user_id")),
    )
    if len(users) > 1:
        raise ErasureError("ambiguous_account", "Multiple accounts match. Resolve ownership first.")
    if (
        User.objects.using("default")
        .filter(pk__in=users)
        .filter(Q(is_staff=True) | Q(is_superuser=True))
        .exists()
        or _rows("management_auth.APIPrincipal").filter(user_id__in=users).exists()
        or _rows("admin.LogEntry").filter(user_id__in=users).exists()
    ):
        raise ErasureError("protected_account", "This account requires a separate staff review.")
    return users


def _select_mail_sequences(plan: ErasurePlan, users: list[int]) -> None:
    mail = apps.get_app_config("cb_mail")
    if mail.models.get("sequenceenrollment") is None:
        return
    enrollment_ids = plan.select("cb_mail.SequenceEnrollment", Q(user_id__in=users))
    # Ownership follows the enrollment, never the step's delivery reference.
    plan.select("cb_mail.SequenceStep", Q(enrollment_id__in=enrollment_ids))


def _plan(email: str, *, lock: bool = False) -> ErasurePlan:
    plan = ErasurePlan(lock, {})
    # Course confirmation takes the existing address lock before its account
    # and pending registration locks. Use the same order during erasure.
    plan.select("courses.EmailVerification", Q(email_normalized=email))
    users = _subject(plan, email)
    _select_mail_sequences(plan, users)
    for label, email_lookup, user_field in _EMAIL_RECORDS:
        criteria = Q(**{email_lookup: email})
        if user_field:
            criteria |= Q(**{f"{user_field}__in": users})
        ids = plan.select(label, criteria)
        if (
            user_field
            and ids
            and _rows(label)
            .filter(pk__in=ids)
            .exclude(Q(**{f"{user_field}__isnull": True}) | Q(**{f"{user_field}__in": users}))
            .exists()
        ):
            raise ErasureError(
                "ownership_conflict",
                "A record with this address is linked to another account. Review ownership.",
            )
    if (
        _rows("event_registrants.DefaultEventHost")
        .filter(email_address_id__in=plan.rows["account.EmailAddress"])
        .exists()
    ):
        raise ErasureError("protected_account", "This address requires a separate staff review.")
    for label, user_field in _ACCOUNT_RECORDS:
        plan.select(label, Q(**{f"{user_field}__in": users}))

    identity_ids = plan.rows["event_registrants.EventRegistrantIdentity"]
    registration_ids = plan.rows["events.EventRegistration"]
    delivery_ids = plan.rows["cb_mail.EmailDelivery"]
    plan.select("event_registrants.EventRegistration", Q(identity_id__in=identity_ids))
    plan.select("event_registrants.EventRegistrantInterestSignal", Q(identity_id__in=identity_ids))
    plan.select(
        "events.EventReminder",
        Q(registration_id__in=registration_ids) | Q(delivery_id__in=delivery_ids),
    )
    plan.select("events.EventFeedback", Q(registration_id__in=registration_ids))
    plan.select("courses.AnnouncementDelivery", Q(email_delivery_id__in=delivery_ids))
    plan.select(
        "cb_coursework.ProjectResultsNotificationRecipient",
        Q(delivery_id__in=delivery_ids) | Q(recipient_user_id__in=users),
    )
    plan.select(
        "slack_access.JoinFlowAppeal",
        Q(join__matched_user_id__in=users) | Q(application__user_id__in=users),
    )
    plan.select(
        "accounts_ext.AccountIdentityAlias", Q(survivor_id__in=users) | Q(source_user_id__in=users)
    )
    plan.select(
        "sessions.Session",
        Q(
            pk__in=_rows("accounts.UserSession")
            .filter(pk__in=plan.rows["accounts.UserSession"])
            .values("session_key")
        ),
    )

    plan.select(
        "courses.AutomatedCertificateIssue",
        Q(enrollment_id__in=plan.rows["courses.Enrollment"]),
    )
    plan.select(
        "cb_curriculum.Certificate", Q(enrollment_id__in=plan.rows["cb_curriculum.Enrollment"])
    )
    certificate_sources = {
        "courses.Enrollment": "certificate_url",
        "cb_curriculum.Enrollment": "certificate_url",
        "courses.AutomatedCertificateIssue": "certificate_url",
        "cb_curriculum.Certificate": "url",
    }
    plan.certificate_references = tuple(
        sorted(
            {
                url
                for label, field in certificate_sources.items()
                for url in _rows(label)
                .filter(pk__in=plan.rows[label])
                .values_list(field, flat=True)
                if url
            }
        )
    )

    _select_cmp_claims(plan, users)

    # Job payloads contain identifiers, so use each handler's exact target
    # field and also catch deliveries attached directly via the job FK.
    job_ids = _rows("cb_mail.EmailDelivery").filter(pk__in=delivery_ids).values("job_id")
    jobs = Q(pk__in=job_ids)
    for handler, field, label in _JOB_TARGETS:
        ids = [str(pk) if isinstance(pk, UUID) else pk for pk in plan.rows[label]]
        if ids:
            jobs |= Q(handler=handler, **{f"payload__{field}__in": ids})
    plan.select("cb_jobs.JobIntent", jobs)
    return plan


def _select_cmp_claims(plan: ErasurePlan, users: list[int]) -> None:
    """Select the CMP import claims that map CMP rows onto erased website rows.

    The claims carry no address, but they link the erased account and learning
    records back to the person's rows in the retained CMP database. Neither
    model has a foreign key, so Django would leave them behind.
    """
    plan.select("accounts.CmpLearnerClaim", Q(user_id__in=users))
    submissions = plan.rows["courses.Submission"]
    project_submissions = plan.rows["courses.ProjectSubmission"]
    reviews = list(
        _rows("courses.PeerReview")
        .filter(
            Q(submission_under_evaluation_id__in=project_submissions)
            | Q(reviewer_id__in=project_submissions)
        )
        .values_list("pk", flat=True)
    )
    targets = {
        "courses_courseregistration": plan.rows["courses.CourseRegistration"],
        "courses_enrollment": plan.rows["courses.Enrollment"],
        "courses_submission": submissions,
        "courses_answer": _rows("courses.Answer").filter(submission_id__in=submissions),
        "courses_projectsubmission": project_submissions,
        "courses_peerreview": reviews,
        "courses_criteriaresponse": _rows("courses.CriteriaResponse").filter(review_id__in=reviews),
        "courses_projectevaluationscore": _rows("courses.ProjectEvaluationScore").filter(
            submission_id__in=project_submissions
        ),
        "courses_userwrappedstatistics": _rows("courses.UserWrappedStatistics").filter(
            user_id__in=users
        ),
    }
    claims = Q(pk__in=[])
    for table, ids in targets.items():
        if isinstance(ids, QuerySet):
            ids = list(ids.values_list("pk", flat=True))
        if ids:
            claims |= Q(table=table, target_id__in=ids)
    plan.select("courses.CmpHistoryClaim", claims)


def _audit(action: str, counts: dict[str, int], context: AuditWriteContext) -> None:
    record_audit_event(
        action=f"privacy.erasure.{action}",
        target_type="privacy.website-records",
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=context,
        metadata={"record_counts": counts},
    )


def inspect_erasure(*, email: str, verify: bool, context: AuditWriteContext) -> dict[str, Any]:
    plan = _plan(email)
    counts = plan.counts()
    result: dict[str, Any] = {"scope": "website_database", "counts": counts}
    if verify:
        result["verified"] = not counts
    else:
        result["certificate_references"] = len(plan.certificate_references)
        result["preview_token"] = signing.dumps(
            plan.fingerprint(email, str(context.api_principal_id)), salt=_PREVIEW_SALT
        )
    _audit("verify" if verify else "preview", counts, context)
    return result


# Delete explicit SET_NULL records and release PROTECT relationships first.
_DELETE_FIRST = (
    "sessions.Session",
    "slack_access.JoinFlowAppeal",
    "accounts_ext.AccountIdentityAlias",
    "event_registrants.EventRegistration",
    "event_registrants.EventRegistrantInterestSignal",
    "event_registrants.EventRegistrantIdentity",
    "events.EventReminder",
    "events.EventFeedback",
    "courses.AnnouncementDelivery",
    "cb_coursework.ProjectResultsNotificationRecipient",
    "cb_mail.ServiceAnnouncementRecipient",
    "events.EventAudienceInvitation",
    # The owned enrollment cascades to its steps; a foreign step still
    # protects its linked delivery and causes erasure to roll back.
    "cb_mail.SequenceEnrollment",
    "cb_mail.EmailDelivery",
    "cb_jobs.JobIntent",
)


def _delete(plan: ErasurePlan) -> dict[str, int]:
    counts: Counter[str] = Counter()
    registrations = plan.rows["courses.CourseRegistration"]
    # A referral is not ownership. The model cascades here, so disconnect the
    # referrals first to preserve the other registrants and their application.
    if registrations:
        _rows("courses.CourseRegistration").filter(referred_by_id__in=registrations).update(
            referred_by=None
        )
    # Delete the account last so every account-owned selector still has the
    # relationship it needs and security audit FKs can be detached normally.
    order = dict.fromkeys(
        (
            *_DELETE_FIRST,
            *(label for label in plan.rows if label != "accounts.User"),
            "accounts.User",
        )
    )
    for label in order:
        ids = plan.rows.get(label)
        if not ids:
            continue
        _, deleted = _rows(label).filter(pk__in=ids).delete()
        counts.update(deleted)
    return dict(sorted(counts.items()))


def apply_erasure(
    *,
    email: str,
    preview_token: str,
    export_token: str,
    certificates_handled: bool,
    context: AuditWriteContext,
) -> dict[str, Any]:
    from .privacy_export import require_matching_export

    try:
        fingerprint = signing.loads(preview_token, salt=_PREVIEW_SALT, max_age=PREVIEW_MAX_AGE)
    except signing.BadSignature:
        raise ErasureError("invalid_preview", "Run preview again before applying.") from None
    try:
        with transaction.atomic(using="default"):
            plan = _plan(email, lock=True)
            if not isinstance(fingerprint, str) or not constant_time_compare(
                fingerprint, plan.fingerprint(email, str(context.api_principal_id))
            ):
                raise ErasureError("stale_preview", "The matches changed. Run preview again.")
            # Erase only what was handed over: the export must cover this exact
            # selection and its current content.
            require_matching_export(plan, email, export_token, str(context.api_principal_id))
            if plan.certificate_references and not certificates_handled:
                raise ErasureError(
                    "certificate_storage_pending",
                    "Handle the certificate files before erasing their database references.",
                )
            if (
                _rows("cb_jobs.JobIntent")
                .filter(pk__in=plan.rows["cb_jobs.JobIntent"], status="running")
                .exists()
                or _rows("cb_mail.EmailDelivery")
                .filter(pk__in=plan.rows["cb_mail.EmailDelivery"], state="leased")
                .exists()
            ):
                raise ErasureError(
                    "delivery_in_progress", "A delivery is running. Retry after it settles."
                )
            counts = _delete(plan)
            if _plan(email).counts():
                raise ErasureError(
                    "matches_remain", "Matches changed during apply. Run preview again."
                )
            _audit("apply", counts, context)
            return {"scope": "website_database", "deleted_counts": counts}
    except (ProtectedError, RestrictedError):
        raise ErasureError(
            "protected_dependency", "A related record requires operator review."
        ) from None
