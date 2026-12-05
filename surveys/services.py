"""Survey lifecycle: create, edit draft, publish a frozen version, close, reopen."""

from django.db import transaction
from django.db.models import Count, Max

from .definition import tally, validate_definition
from .models import Survey, SurveyContact, SurveyResponse, SurveyVersion

validate = validate_definition


class SurveyError(ValueError):
    pass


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
    version = SurveyVersion.objects.create(
        survey=survey, number=number, definition=survey.draft_definition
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


@transaction.atomic
def submit(version: SurveyVersion, token, answers: dict, contacts=()) -> bool:
    """Store a response once per token; return False when the token was already used.

    Contacts are written in the same transaction but with no link to the response.
    """
    _, created = SurveyResponse.objects.get_or_create(
        version=version, submission_token=token, defaults={"answers": answers}
    )
    if created:
        for purpose, email in contacts:
            SurveyContact.objects.get_or_create(version=version, purpose=purpose, email=email)
    return created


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
        "contact_counts": {
            row["purpose"]: row["n"]
            for row in SurveyContact.objects.filter(version__survey=survey)
            .values("purpose")
            .annotate(n=Count("id"))
        },
        "per_version": sorted(per_version.items()),
        "live_version": live,
        "questions": questions,
    }


def add_contact(version: SurveyVersion, purpose: str, email: str) -> None:
    """Store an after-submit opt-in on its own; nothing ties it to any response."""
    SurveyContact.objects.get_or_create(version=version, purpose=purpose, email=email)
