"""Self-contained validators referenced by historical course migrations."""

from __future__ import annotations

from django.core.exceptions import ValidationError

# These are the keys accepted by migration 0042. A change to the set needs a
# new validator so historical model states keep their original validation.
_REGISTRATION_QUESTION_KEYS = frozenset(
    {
        "experience",
        "prereq_python",
        "prereq_docker",
        "prereq_http_apis",
        "prereq_cli",
        "motivation",
        "comment",
        "accepted_nebius_sharing",
    }
)


def validate_registration_questions(value: object) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValidationError("Registration questions must be a list of question keys.")
    unknown = sorted(set(value) - _REGISTRATION_QUESTION_KEYS)
    if unknown:
        raise ValidationError(f"Unknown registration questions: {', '.join(unknown)}.")
