"""Signing up to fill in a survey: accounts, profile answers, the newsletter box and the tree email.

Issue #596.  The response stays anonymous unless the respondent chooses
otherwise:

* **Signed in.**  The response is linked to the account at once.  Questions
  whose answer the profile already holds are not asked (the profile's value is
  recorded as the answer); the rest of the profile questions fill the
  profile's empty fields.  The newsletter box shows only to an account with no
  recorded newsletter decision.  The "your tree" email goes to the account
  address; it carries the newsletter confirm link only when a ticked box is
  still pending (``accounts.services.newsletter_consent``).
* **Signed out, with an email address.**  Nothing is created yet.  The tree
  email carries one confirmation link; its page has one button, and that POST
  is the double opt-in (email-verification-and-list-quality.md): it resolves
  or creates the account for the address (``accounts.services.confirmed_accounts``),
  links the response, fills the profile (only empty fields of an existing
  account) and, if the box was ticked, activates the newsletter.  An address
  already subscribed is never subscribed twice.
* **Signed out, no address.**  Anonymous, as before; the thank-you page still
  offers the tree.
"""

from __future__ import annotations

import re
from typing import Any

from django.core import signing
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.services import newsletter_consent
from accounts.services.confirmed_accounts import account_for_confirmed_email
from course_management.package_mail import mail_idempotency_key, send_package_mail
from courses.models.learner_profile import ensure_learner_profile, learner_profile_for

from . import tree
from .definition import PROFILE_FIELDS, is_country_question, profile_questions
from .models import SurveyResponse

SURVEY_CONSENT_SOURCE = "community survey"
PURPOSE_TREE = "survey-tree"
CONFIRM_SALT = "surveys.response-confirm"
CONFIRM_MAX_AGE_SECONDS = 7 * 24 * 3600
MAX_NAME = 60
PROFILE_FIELD_NAMES = {
    "country": "your country",
    "company_name": "your company",
    "years_experience": "your years of experience",
}


# ---- profile answers ------------------------------------------------------


def _fits(question: dict, value: str) -> bool:
    """Whether a profile value is an answer this question accepts."""

    if is_country_question(question) or PROFILE_FIELDS[question["profile_field"]] is not None:
        return value in {o["value"] for o in question.get("options", [])}
    return 0 < len(value) <= 300


def _listed_country(question: dict, value: str) -> str:
    """The version's own spelling of a profile country, matched ignoring case and spacing."""

    def key(text: str) -> str:
        return " ".join(text.casefold().split())

    wanted = key(value)
    return next((o["value"] for o in question.get("options", []) if key(o["value"]) == wanted), "")


def known_profile_answers(definition, user) -> dict[str, str]:
    """question id -> the signed-in respondent's profile value, for questions not asked again.

    A country question is never asked once the profile holds any country.  A
    value the version's list spells differently ("spain") records the listed
    spelling; one the list does not hold at all maps to ``""``: the question is
    skipped and left unanswered, and the profile keeps what it says.
    """

    profile = learner_profile_for(user) if user is not None else None
    if profile is None:
        return {}
    by_id = {q["id"]: q for q in definition["questions"]}
    known = {}
    for qid, field in profile_questions(definition).items():
        value = str(getattr(profile, field, "") or "").strip()
        if not value:
            continue
        if is_country_question(by_id[qid]):
            known[qid] = _listed_country(by_id[qid], value)
        elif _fits(by_id[qid], value):
            known[qid] = value
    return known


def apply_profile_answers(user, definition, answers: dict, *, only_blank: bool) -> list[str]:
    """Write the profile questions' answers to the member profile; return the fields written."""

    fields = {
        field: str(answers[qid])
        for qid, field in profile_questions(definition).items()
        if isinstance(answers.get(qid), str) and answers[qid]
    }
    if not fields:
        return []
    profile = ensure_learner_profile(user)
    written = [
        field
        for field, value in fields.items()
        if not (only_blank and getattr(profile, field)) and getattr(profile, field) != value
    ]
    for field in written:
        setattr(profile, field, fields[field])
    if written:
        profile.save(update_fields=written)
    return written


def asks_newsletter(user) -> bool:
    """The box shows to a signed-out visitor and to an account with no recorded decision."""

    if user is None:
        return True
    return not newsletter_consent.has_newsletter_decision(user)


# ---- confirmation link (signed-out respondents) ---------------------------


def confirmation_token(response: SurveyResponse) -> str:
    return signing.dumps({"r": str(response.pk), "e": response.contact_email}, salt=CONFIRM_SALT)


def response_for_token(slug: str, token: str) -> SurveyResponse | None:
    """The response a confirmation link names, or None (expired, forged, or mismatched)."""

    try:
        payload = signing.loads(token or "", salt=CONFIRM_SALT, max_age=CONFIRM_MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    response = (
        SurveyResponse.objects.select_related("version__survey")
        .filter(pk=payload.get("r"), version__survey__slug=slug)
        .first()
    )
    if response is None or not response.contact_email or response.contact_email != payload.get("e"):
        return None
    return response


@transaction.atomic
def confirm(response: SurveyResponse) -> tuple[Any, bool]:
    """The confirmation click: account, link, profile, newsletter.  ``(user, created)``.

    Idempotent: a second click finds the response confirmed and changes nothing.
    ``user`` is None when the address is held by more than one account.
    """

    response = SurveyResponse.objects.select_for_update().get(pk=response.pk)
    if response.confirmed_at is not None:
        return response.user, False
    user, created = account_for_confirmed_email(
        response.contact_email, first_name=response.respondent_name
    )
    response.confirmed_at = timezone.now()
    if user is not None and response.user_id is None:
        response.user = user
    response.save(update_fields=["confirmed_at", "user"])
    if user is not None:
        apply_profile_answers(
            user, response.version.definition, response.answers, only_blank=not created
        )
        if response.newsletter_requested:
            newsletter_consent.activate_confirmed_consent(user, source=SURVEY_CONSENT_SOURCE)
    return user, created


# ---- after a new response -------------------------------------------------


@transaction.atomic
def after_submit(response: SurveyResponse, user, *, newsletter: bool) -> None:
    """Link, fill the profile, record the box and send the tree email for a new response."""

    definition = response.version.definition
    if user is not None:
        response.user = user
        response.save(update_fields=["user"])
        apply_profile_answers(user, definition, response.answers, only_blank=True)
        confirm_url = ""
        if newsletter and asks_newsletter(user):
            state = newsletter_consent.request_consent_in_flow_mail(
                user, source=SURVEY_CONSENT_SOURCE
            )
            if state == newsletter_consent.STATE_PENDING:
                confirm_url = newsletter_consent.confirm_url(user)
        if user.email:
            send_tree_email(
                response,
                to=user.email,
                user=user,
                confirm_url=confirm_url,
                confirm_note=NEWSLETTER_NOTE if confirm_url else "",
            )
        return
    if response.contact_email:
        slug = response.version.survey.slug
        confirm_url = (
            f"{tree.site_url()}"
            f"{reverse('surveys:confirm', args=[slug, confirmation_token(response)])}"
        )
        send_tree_email(
            response,
            to=response.contact_email,
            user=None,
            confirm_url=confirm_url,
            confirm_note=account_note(definition, response),
        )


NEWSLETTER_NOTE = (
    "You asked for the weekly DataTalks.Club newsletter. Confirm that this is your "
    "address and we will start sending it. Nothing is sent until you click."
)


def account_note(definition, response: SurveyResponse) -> str:
    parts = [
        "Confirming creates your free DataTalks.Club account with this address "
        "(or links your answers to the account you already have)"
    ]
    profile_labels = [
        PROFILE_FIELD_NAMES[field]
        for qid, field in profile_questions(definition).items()
        if qid in response.answers
    ]
    if profile_labels:
        parts.append("and saves " + ", ".join(profile_labels) + " to your profile")
    if response.newsletter_requested:
        parts.append("and starts the weekly newsletter you asked for")
    return (
        " ".join(parts)
        + ". You need to click to finish; the link works for 7 days. "
        + "If you did not fill in the survey, ignore this email and nothing happens."
    )


# ---- the tree email -------------------------------------------------------

_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]#!|~])")


def _plain(text: Any) -> str:
    """One line of the respondent's own text, inert as markdown."""

    return _MARKDOWN_SPECIAL.sub(r"\\\1", " ".join(str(text).split()))


def answers_summary(definition, answers: dict) -> str:
    """The answers as a markdown list, in the order they were asked."""

    lines = []
    for question in definition["questions"]:
        qid = question["id"]
        if qid not in answers:
            continue
        labels = {o["value"]: o["label"] for o in question.get("options") or []}
        value = answers[qid]
        values = value if isinstance(value, list) else [value]
        shown = ", ".join(_plain(labels.get(v, v)) for v in values)
        note = answers.get(f"{qid}.specify")
        if note:
            shown += f" ({_plain(note)})"
        lines.append(f"- **{_plain(question['prompt'])}**  \n  {shown}")
    return "\n".join(lines)


def tree_email_context(response: SurveyResponse, *, confirm_url: str, confirm_note: str) -> dict:
    urls = tree.tree_urls(response)
    survey = response.version.survey
    user = response.user
    account_name = (user.get_full_name() or user.first_name) if user is not None else ""
    return {
        # site_name and user_name come from core.mail_context (the
        # MAIL_CONTEXT_RESOLVER every send uses); the greeting prefers the
        # account's name, else the name typed into the form.
        "greeting_name": account_name.strip() or response.respondent_name,
        "survey_title": survey.title,
        "confirm_url": confirm_url,
        "confirm_note": confirm_note,
        "tree_page_url": urls["page"],
        "tree_image_url": urls["png"],
        "tree_square_url": urls["square"],
        "tree_pdf_url": urls["pdf"],
        "answers_summary": answers_summary(response.version.definition, response.answers),
    }


def send_tree_email(
    response: SurveyResponse, *, to: str, user, confirm_url: str, confirm_note: str
):
    return send_package_mail(
        purpose=PURPOSE_TREE,
        to=to,
        context=tree_email_context(response, confirm_url=confirm_url, confirm_note=confirm_note),
        idempotency_key=mail_idempotency_key(PURPOSE_TREE, str(response.pk)),
        category="account",
        user=user,
    )
