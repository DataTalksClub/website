"""Attach survey answers to accounts and queue opted-in mail.

Guests can submit without identifying themselves. A browser continuation can
attach a guest response after sign-in. Previously issued email confirmation
links still resolve the account for the original address.
"""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from typing import Any
from uuid import UUID

from allauth.account.utils import get_next_redirect_url
from community_base.mail.models import EmailDelivery
from django.core import signing
from django.db import transaction
from django.db.models import CharField, Exists, OuterRef, Value
from django.db.models.functions import Cast, Concat
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from accounts.services import newsletter_consent
from accounts.services.confirmed_accounts import account_for_confirmed_email
from accounts.services.email_verification import is_account_email_verified
from course_management.package_mail import mail_idempotency_key, send_package_mail
from courses.models.learner_profile import ensure_learner_profile, learner_profile_for

from . import tree
from .definition import PROFILE_FIELDS, is_country_question, profile_questions
from .models import SurveyResponse

SURVEY_CONSENT_SOURCE = "community survey"
PURPOSE_TREE = "survey-tree"
CONFIRM_SALT = "surveys.response-confirm"
CERTIFICATE_SALT = "surveys.response-certificate"
CONFIRM_MAX_AGE_SECONDS = 7 * 24 * 3600
MAX_CERTIFICATE_NAME = 150
CERTIFICATE_CLAIM_SESSION_KEY = "survey-certificate-claim"
CERTIFICATE_CLAIM_MAX_AGE = timedelta(days=1)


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


def profile_full_name(user) -> str:
    """The name a signed-in respondent's certificate carries, or "".

    The profile's "Name" (``LearnerProfile.certificate_name``, the name the
    site prints on every certificate), else the account's first and last name
    (``get_full_name``).  Never the username or the address.
    """

    if not getattr(user, "pk", None):
        return ""
    profile = learner_profile_for(user)
    name = (
        str(getattr(profile, "certificate_name", "") or "").strip()
        or (user.get_full_name() or "").strip()
    )
    return " ".join(name.split())[:MAX_CERTIFICATE_NAME]


def account_address(user) -> str:
    """The signed-in respondent's own address, if mail can go there, else "".

    An account without a valid address cannot be sent a certificate, so the page
    does not offer one (and the server ignores the box).
    """

    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    email = str(getattr(user, "email", "") or "").strip() if user is not None else ""
    try:
        validate_email(email)
    except ValidationError:
        return ""
    return email


def verified_account_address(user) -> str:
    """Return the account's current email only after its ownership is proved."""
    address = account_address(user)
    return address if address and is_account_email_verified(user, address) else ""


def asks_newsletter(user) -> bool:
    """The box shows to an account with no recorded decision."""

    return bool(account_address(user)) and not newsletter_consent.has_newsletter_decision(user)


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


def certificate_token(response: SurveyResponse) -> str:
    """The private certificate link's token: signed, carried only by the respondent's email."""

    return signing.dumps({"r": str(response.pk)}, salt=CERTIFICATE_SALT)


def certificate_url(response: SurveyResponse, *, preview: bool = False) -> str:
    slug = response.version.survey.slug
    route = "surveys:certificate-preview" if preview else "surveys:certificate"
    path = reverse(route, args=[slug, certificate_token(response)])
    return f"{tree.site_url()}{path}"


def response_for_certificate(slug: str, token: str) -> SurveyResponse | None:
    """The response a certificate link names, or None (forged, other survey, not asked for)."""

    try:
        payload = signing.loads(token or "", salt=CERTIFICATE_SALT)
    except signing.BadSignature:
        return None
    response = (
        SurveyResponse.objects.select_related("version__survey")
        .filter(pk=payload.get("r"), version__survey__slug=slug, certificate_requested=True)
        .first()
    )
    if response and _uses_submit_first(response) and not certificate_issued(response):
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
    typed = response.respondent_name or response.certificate_name
    user, created = account_for_confirmed_email(
        response.contact_email, first_name=(typed.split() or [""])[0]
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


# ---- new responses and browser continuation -------------------------------


def _uses_submit_first(response: SurveyResponse) -> bool:
    # Writes made before the survey opted in keep their original certificate policy.
    return response.version.survey.account_after_submit and response.edit_token_digest is None


def certificate_claim_response(request, target=None, *, user=None) -> SurveyResponse | None:
    """Resolve the short-lived, explicitly requested signup continuation."""
    if request is None:
        return None
    claim = getattr(request, "session", {}).get(CERTIFICATE_CLAIM_SESSION_KEY)
    if not isinstance(claim, dict):
        return None
    slug = claim.get("slug")
    if not isinstance(slug, str) or not slug:
        return None
    try:
        response_id = UUID(claim.get("response_id", ""))
        claim_url = reverse("surveys:request-certificate", args=[slug])
    except (AttributeError, NoReverseMatch, TypeError, ValueError):
        return None
    target = target if target is not None else get_next_redirect_url(request)
    if target != claim_url:
        return None
    response = SurveyResponse.objects.filter(
        pk=response_id,
        version__survey__slug=slug,
        version__survey__account_after_submit=True,
        edit_token_digest__isnull=True,
        submitted_at__gte=timezone.now() - CERTIFICATE_CLAIM_MAX_AGE,
        contact_email="",
    ).first()
    if response is None:
        return None
    if response.user_id is None and response.confirmed_at is None:
        return response
    return response if user is not None and response.user_id == user.pk else None


def pending_account_certificate(user, slug):
    """Find a recent pending request after authentication on another device."""
    if not getattr(user, "pk", None):
        return None
    return (
        SurveyResponse.objects.select_related("version__survey")
        .filter(
            user_id=user.pk,
            version__survey__slug=slug,
            version__survey__account_after_submit=True,
            edit_token_digest__isnull=True,
            certificate_requested=True,
            certificate_name_confirmed_at__isnull=True,
            submitted_at__gte=timezone.now() - CERTIFICATE_CLAIM_MAX_AGE,
        )
        .first()
    )


def certificate_issued(response: SurveyResponse) -> bool:
    """A named certificate is available once its email has been queued."""
    return bool(
        response.user_id
        and response.certificate_requested
        and response.certificate_name
        and EmailDelivery.objects.filter(
            idempotency_key=mail_idempotency_key(PURPOSE_TREE, str(response.pk))
        ).exists()
    )


def _queue_verified_certificate(response, user) -> bool:
    """Queue once while holding the response lock."""
    if not response.certificate_name_confirmed_at or not response.certificate_name:
        return False
    if certificate_issued(response):
        return True
    address = verified_account_address(user)
    if not address:
        return False
    send_tree_email(response, to=address, user=user, confirm_url="", confirm_note="")
    return True


def _locked_owned_response(response_id, user):
    user_id = getattr(user, "pk", None)
    if user_id is None:
        return None
    return (
        SurveyResponse.objects.select_for_update(of=("self",))
        .select_related("version__survey")
        .filter(
            pk=response_id,
            user_id=user_id,
            version__survey__account_after_submit=True,
            edit_token_digest__isnull=True,
        )
        .first()
    )


def _queue_when_ready(response, user):
    if response.certificate_name_confirmed_at and not _queue_verified_certificate(response, user):
        # Recheck once our request is visible if verification raced its creation.
        transaction.on_commit(
            partial(queue_pending_certificates, user.pk, response.pk), robust=True
        )


@transaction.atomic
def request_account_certificate(response_id, user) -> bool:
    """Record intent, then queue if the owner has confirmed the name and email."""
    response = _locked_owned_response(response_id, user)
    if response is None:
        return False
    if not response.certificate_requested:
        response.certificate_requested = True
        response.save(update_fields=["certificate_requested"])
    _queue_when_ready(response, user)
    return True


@transaction.atomic
def confirm_account_certificate_name(response_id, user, *, name=None, previewed_name=None) -> bool:
    """Confirm the profile name, optionally updating it before issuing."""
    response = _locked_owned_response(response_id, user)
    if response is None or not response.certificate_requested:
        return False
    if response.certificate_name_confirmed_at or certificate_issued(response):
        _queue_when_ready(response, user)
        return True
    profile = ensure_learner_profile(user)
    if name is None:
        name = profile_full_name(user)
        if name != previewed_name:
            return False
    name = " ".join(name.split())
    if not 0 < len(name) <= MAX_CERTIFICATE_NAME:
        return False
    if profile.certificate_name != name:
        profile.certificate_name = name
        profile.save(update_fields=["certificate_name"])
    response.certificate_name = name
    response.certificate_name_confirmed_at = timezone.now()
    response.save(update_fields=["certificate_name", "certificate_name_confirmed_at"])
    _queue_when_ready(response, user)
    return True


def _certificate_candidate_responses(user_id, response_id=None):
    """The account's responses whose certificate may still be waiting.

    One filter builder for both passes of ``queue_pending_certificates``: the
    unlocked pre-check and the locked pass read the same candidate set, so a
    pre-check hit is exactly what the ``FOR UPDATE`` pass takes.  Pinned to
    the primary, like the locked pass -- a candidate the standby has not
    replayed yet would silently skip the very recheck that came to catch it.
    """

    responses = SurveyResponse.objects.filter(
        user_id=user_id,
        user__is_active=True,
        certificate_requested=True,
        certificate_name_confirmed_at__isnull=False,
        version__survey__account_after_submit=True,
        edit_token_digest__isnull=True,
    )
    if response_id is not None:
        responses = responses.filter(pk=response_id)
    if transaction.get_connection().vendor == "postgresql":
        # PostgreSQL renders the response UUID in the same form as the mail
        # key. Skip responses with a durable delivery in the query snapshot.
        # Keep the live check for the rest: waiting on a response lock can
        # leave the snapshot older than a concurrent certificate delivery.
        delivery_key = Concat(
            Value(mail_idempotency_key(PURPOSE_TREE) + ":"),
            Cast(OuterRef("pk"), output_field=CharField()),
        )
        responses = responses.filter(
            ~Exists(EmailDelivery.objects.filter(idempotency_key=delivery_key))
        )
    return responses


def queue_pending_certificates(user_id, response_id=None, verified_address=None) -> None:
    """Issue pending named certificates when the account can receive them.

    Every address verification and account creation calls this, and almost
    always nothing waits: an unlocked ``EXISTS`` answers that from one round
    trip, instead of opening a transaction -- a ``BEGIN`` and a ``COMMIT``
    around the locked query -- to look at zero rows.  A response that turns
    pending while the pre-check runs does not rely on it either way: the
    write that confirmed its name queues it through ``_queue_when_ready``'s
    ``on_commit`` pass.  With candidates present the locked pass runs exactly
    as before.
    """

    if verified_address is not None:
        from accounts.models import User
        from slack_access.models import SlackPendingCodeJoin

        has_candidate = Exists(
            _certificate_candidate_responses(user_id, response_id).filter(user_id=OuterRef("pk"))
        )
        has_pending_code = Exists(SlackPendingCodeJoin.objects.filter(user_id=OuterRef("pk")))
        candidate, pending_code = User.objects.using("default").filter(pk=user_id).annotate(
            _has_candidate=has_candidate,
            _has_pending_code=has_pending_code,
        ).values_list("_has_candidate", "_has_pending_code").first() or (False, False)
        if not candidate and not pending_code:
            verified_address.__dict__["_dtc_no_pending_code_join"] = True
            return
        if not candidate:
            return
        _issue_pending_certificates(user_id, response_id)
        return

    if not _certificate_candidate_responses(user_id, response_id).using("default").exists():
        return
    _issue_pending_certificates(user_id, response_id)


@transaction.atomic
def _issue_pending_certificates(user_id, response_id=None) -> None:
    """Take the candidate rows' locks and queue what they can issue."""

    responses = (
        _certificate_candidate_responses(user_id, response_id)
        .select_for_update(of=("self",))
        .select_related("version__survey", "user")
        .order_by("pk")
    )
    for response in responses:
        _queue_verified_certificate(response, response.user)


@transaction.atomic
def attach_guest_response(response_id, user, certificate: bool) -> bool:
    """Claim a browser-authorized response once and queue its optional certificate."""
    response = (
        SurveyResponse.objects.select_for_update(of=("self",))
        .select_related("version__survey")
        .filter(pk=response_id)
        .first()
    )
    if response is None:
        return False
    submit_first = _uses_submit_first(response)
    if response.user_id is not None:
        if response.user_id != user.pk:
            return False
        return (
            request_account_certificate(response.pk, user) if submit_first and certificate else True
        )
    if response.confirmed_at is not None or response.contact_email:
        return False

    if submit_first:
        if response.submitted_at < timezone.now() - CERTIFICATE_CLAIM_MAX_AGE:
            return False
    elif certificate and not account_address(user):
        return False
    response.confirmed_at = timezone.now()
    response.certificate_requested = certificate
    if not submit_first:
        response.certificate_name = profile_full_name(user) if certificate else ""
    response.save(update_fields=["confirmed_at", "certificate_requested", "certificate_name"])
    after_submit(response, user)
    return True


def after_submit(response: SurveyResponse, user) -> bool:
    """Link and queue mail. Return whether the mail asks for newsletter confirmation."""
    # take() stores the owner in the response INSERT itself; only link here when
    # the row does not carry this account yet (guest continuation, confirmation).
    if response.user_id != (user.pk if user is not None else None):
        response.user = user
        response.save(update_fields=["user"])
    apply_profile_answers(user, response.version.definition, response.answers, only_blank=True)
    if _uses_submit_first(response):
        if response.certificate_requested:
            request_account_certificate(response.pk, user)
        if response.newsletter_requested and asks_newsletter(user):
            state = newsletter_consent.record_signup_email_choice(
                user, subscribe=True, source=SURVEY_CONSENT_SOURCE
            )
            return state == newsletter_consent.STATE_PENDING
        return False

    confirm_url = ""
    if response.newsletter_requested and asks_newsletter(user):
        state = newsletter_consent.request_consent_in_flow_mail(user, source=SURVEY_CONSENT_SOURCE)
        if state == newsletter_consent.STATE_PENDING:
            confirm_url = newsletter_consent.confirm_url(user)
    address = account_address(user)
    if not address or not (response.certificate_requested or confirm_url):
        return False
    send_tree_email(
        response,
        to=address,
        user=user,
        confirm_url=confirm_url,
        confirm_note=NEWSLETTER_NOTE if confirm_url else "",
    )
    return bool(confirm_url)


NEWSLETTER_NOTE = (
    "You asked for the weekly DataTalks.Club newsletter. Please confirm your "
    "subscription to start receiving it."
)


# ---- the tree email -------------------------------------------------------


def tree_email_context(response: SurveyResponse, *, confirm_url: str, confirm_note: str) -> dict:
    urls = tree.tree_urls(response)
    survey = response.version.survey
    user = response.user
    account_name = (user.get_full_name() or user.first_name) if user is not None else ""
    return {
        # site_name and user_name come from core.mail_context (the
        # MAIL_CONTEXT_RESOLVER every send uses); the greeting prefers the
        # account's name, else the name typed into the form.
        "greeting_name": account_name.strip()
        or response.respondent_name
        or response.certificate_name,
        "survey_title": survey.title,
        "confirm_url": confirm_url,
        "confirm_note": confirm_note,
        "tree_page_url": urls["page"],
        # A rolling release can still pin the previous Relay template version.
        "tree_image_url": urls["png"],
        "tree_square_url": urls["square"],
        "tree_pdf_url": urls["pdf"],
        "certificate_url": certificate_url(response) if response.certificate_requested else "",
        "certificate_image_url": (
            certificate_url(response, preview=True) if response.certificate_requested else ""
        ),
        "edit_url": (
            tree.site_url()
            + reverse("surveys:edit-account-response", args=[survey.slug, response.share_id])
            if user is not None
            else ""
        ),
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
