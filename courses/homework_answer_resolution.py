"""Resolve legacy and source-managed homework answers at one boundary."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from community_base.coursework.answer_crypto import (
    AnswerPayload,
    HomeworkAnswerCryptoError,
    HomeworkAnswerKeyring,
    HomeworkAnswerKeyUnavailable,
    decrypt_answer,
    parse_keyring,
)
from django.conf import settings
from django.core.cache import cache

if TYPE_CHECKING:
    from courses.models.homework import Question

logger = logging.getLogger(__name__)

ANSWER_KEY_UNAVAILABLE_EVENT = "homework_answer_key_unavailable"
# One Telegram notice per question per hour: the public stats page is hit by
# crawlers, and an alert per page view would bury the channel.  Every hit is
# still logged at ERROR.
_ALERT_INTERVAL_SECONDS = 60 * 60


def configured_keyring() -> HomeworkAnswerKeyring:
    """Load the dedicated answer keyring from the runtime configuration."""

    serialized = getattr(settings, "COURSE_HOMEWORK_ANSWER_KEYRING", "")
    if not serialized:
        raise HomeworkAnswerKeyUnavailable("homework answer key is unavailable")
    return parse_keyring(serialized)


def resolve_correct_answer(
    question: Question,
    *,
    keyring: HomeworkAnswerKeyring | None = None,
) -> str:
    """Return the existing canonical answer representation for a question.

    DB-managed questions continue to use ``correct_answer`` exactly as before. Source-managed
    questions decrypt only at this boundary and convert stable source option IDs back to the
    one-based indices expected by the existing answer-checking code.
    """

    if question.answer_envelope is None:
        return question.correct_answer or ""

    if not question.source_question_id:
        raise HomeworkAnswerCryptoError("source question identity is missing")

    answer_keyring = keyring or configured_keyring()
    payload = decrypt_answer(
        question.answer_envelope,
        course_slug=question.homework.course.course.slug,
        homework_slug=question.homework.slug,
        question_id=question.source_question_id,
        keyring=answer_keyring,
    )
    if question.has_choice_answers():
        return _choice_answer_indices(question, payload)
    return _free_form_answer(payload)


def _choice_answer_indices(question: Question, payload: AnswerPayload) -> str:
    option_ids = payload.get("option_ids")
    source_option_ids = question.source_option_ids
    if (
        not isinstance(option_ids, list)
        or not option_ids
        or not isinstance(source_option_ids, list)
    ):
        raise HomeworkAnswerCryptoError("source choice answer is invalid")

    positions = {option_id: index for index, option_id in enumerate(source_option_ids, start=1)}
    try:
        indices = [positions[option_id] for option_id in option_ids]
    except (KeyError, TypeError):
        raise HomeworkAnswerCryptoError("source choice answer is invalid") from None
    if len(set(indices)) != len(indices):
        raise HomeworkAnswerCryptoError("source choice answer is invalid")
    return ",".join(str(index) for index in indices)


def _free_form_answer(payload: AnswerPayload) -> str:
    if set(payload) != {"value"}:
        raise HomeworkAnswerCryptoError("source free-form answer is invalid")
    value = payload["value"]
    if value is None:
        return ""
    if isinstance(value, bool):
        return json.dumps(value)
    return str(value)


def report_unavailable_answer(question: Question, error: HomeworkAnswerCryptoError) -> None:
    """Tell operators that a question's answer key cannot be resolved.

    Only identifiers and the exception class are reported: never the envelope,
    key material, the exception text or the answer.
    """

    identifiers = {"question_id": question.pk, "homework_id": question.homework_id}
    logger.error(
        ANSWER_KEY_UNAVAILABLE_EVENT,
        extra={**identifiers, "error_class": type(error).__name__},
    )
    if not cache.add(f"{ANSWER_KEY_UNAVAILABLE_EVENT}:{question.pk}", 1, _ALERT_INTERVAL_SECONDS):
        return
    from core.operator_alerts import notify_operator_alert, safe_error_fields

    try:
        notify_operator_alert(ANSWER_KEY_UNAVAILABLE_EVENT, identifiers)
    except Exception as alert_error:
        logger.error(
            f"{ANSWER_KEY_UNAVAILABLE_EVENT}_alert_failed",
            extra={**identifiers, **safe_error_fields(alert_error)},
        )
