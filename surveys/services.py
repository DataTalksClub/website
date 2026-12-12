"""Survey lifecycle and responses: create, publish, close, submit, edit by private link."""

import hashlib
import secrets
import uuid

from django.db import transaction
from django.db.models import Count, Max
from django.utils import timezone

from .definition import resolve_definition, tally, validate_definition
from .models import COMMUNITY_SERIES, Survey, SurveyResponse, SurveyVersion

validate = validate_definition


class SurveyError(ValueError):
    pass


def public_editions():
    """The community-survey editions a visitor may see: published, never a draft.

    Any other survey (a one-off or private form) stays off the public directory and
    has no pending-results page.  Newest edition first.
    """
    return (
        Survey.objects.filter(series=COMMUNITY_SERIES, versions__isnull=False)
        .exclude(status=Survey.Status.DRAFT)
        .distinct()
        .order_by("-edition", "-created_at")
    )


def create_survey(*, slug: str, title: str) -> Survey:
    return Survey.objects.create(slug=slug, title=title.strip())


def save_draft(survey: Survey, definition) -> list[str]:
    """Store the draft as given; return validation problems (the draft is kept either way)."""
    survey.draft_definition = definition
    survey.save(update_fields=["draft_definition", "updated_at"])
    return validate_definition(definition)


@transaction.atomic
def publish(survey: Survey) -> SurveyVersion:
    survey = Survey.objects.select_for_update().get(pk=survey.pk)
    problems = validate_definition(survey.draft_definition)
    if problems:
        raise SurveyError(problems[0])
    number = (survey.versions.aggregate(n=Max("number"))["n"] or 0) + 1
    # Shared option lists (``options_source``) are frozen into the version here.
    version = SurveyVersion.objects.create(
        survey=survey, number=number, definition=resolve_definition(survey.draft_definition)
    )
    survey.status = Survey.Status.OPEN
    survey.save(update_fields=["status", "updated_at"])
    return version


def close(survey: Survey) -> None:
    survey.status = Survey.Status.CLOSED
    survey.save(update_fields=["status", "updated_at"])


def reopen(survey: Survey) -> None:
    if survey.live_version is None:
        raise SurveyError("Publish a version before opening the survey.")
    survey.status = Survey.Status.OPEN
    survey.save(update_fields=["status", "updated_at"])


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def submit(version: SurveyVersion, token, answers: dict, contact_email: str = "") -> str | None:
    """Store a response once per submission token.

    Returns the new private edit token (shown once, only its digest is kept), or
    ``None`` when this submission token was already used (a double submit).
    """
    _, edit_token = submit_response(version, token, answers, contact_email)
    return edit_token


def submit_response(
    version: SurveyVersion,
    token,
    answers: dict,
    contact_email: str = "",
    *,
    respondent_name: str = "",
    newsletter_requested: bool = False,
    certificate_requested: bool = False,
    certificate_name: str = "",
) -> tuple[SurveyResponse, str | None]:
    """``submit`` that also returns the response; every new response gets a tree share id."""
    edit_token = secrets.token_urlsafe(32)
    response, created = SurveyResponse.objects.get_or_create(
        version=version,
        submission_token=token,
        defaults={
            "answers": answers,
            "edit_token_digest": token_digest(edit_token),
            "contact_email": contact_email,
            "contact_purpose": (version.definition.get("contact") or {}).get("purpose", "")
            if contact_email
            else "",
            "share_id": uuid.uuid4(),
            "respondent_name": respondent_name,
            "newsletter_requested": newsletter_requested,
            "certificate_requested": certificate_requested,
            "certificate_name": certificate_name if certificate_requested else "",
        },
    )
    return response, (edit_token if created else None)


def submit_without_edit_link(version, token, answers, *, newsletter_requested=False):
    """Record the response before account entry, without giving it a bearer edit token."""
    return SurveyResponse.objects.get_or_create(
        version=version,
        submission_token=token,
        defaults={
            "answers": answers,
            "share_id": uuid.uuid4(),
            "newsletter_requested": newsletter_requested,
        },
    )


def find_editable(slug: str, token: str) -> SurveyResponse | None:
    """The response a private link belongs to, or None. Never distinguishes why."""
    if not token or len(token) > 100:
        return None
    return (
        SurveyResponse.objects.select_related("version__survey")
        .filter(edit_token_digest=token_digest(token), version__survey__slug=slug)
        .first()
    )


def update_response(response: SurveyResponse, answers: dict) -> None:
    """Edit answers in place without touching contact or account ownership."""
    response.answers = answers
    response.updated_at = timezone.now()
    response.save(update_fields=["answers", "updated_at"])


def aggregate(survey: Survey) -> dict:
    """Counts only: totals per version and choice/scale tallies for the live version."""
    per_version = {
        row["version__number"]: row["n"]
        for row in SurveyResponse.objects.filter(version__survey=survey)
        .values("version__number")
        .annotate(n=Count("id"))
    }
    live = survey.live_version
    questions = []
    if live is not None:
        rows = list(live.responses.values_list("answers", flat=True))
        questions = tally(live.definition, rows)
    return {
        "total": sum(per_version.values()),
        "with_results_address": SurveyResponse.objects.filter(version__survey=survey)
        .exclude(contact_email="")
        .count(),
        "per_version": sorted(per_version.items()),
        "live_version": live,
        "questions": questions,
    }
