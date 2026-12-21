"""The registration section of a course page: its states and its one POST.

Owner decision 2026-12-06: registration lives on the course page
``/courses/<slug>`` in one section (``#register``).  This module decides which
state that section shows and handles the form it posts; the templates are
``courses/_registration_panel.html`` (the frame) and one include per state:

* ``new_visitor`` -- one form: email (or Google/GitHub/Slack), profile,
  application questions, newsletter box.  Submitting keeps the answers in a
  ``PendingCourseRegistration`` and emails the confirm link;
* ``check_email`` -- the address, "resend" and "use a different address";
* ``member`` -- a signed-in member: one click when the profile is complete
  and recently confirmed, else only the missing fields plus the "Is this
  still correct?" summary of the stored name, country and role;
* ``done`` -- registered, application received/rejected, or an unverified
  member's "check your inbox";
* ``anonymous_form`` -- the full anonymous form, only while the
  ``REGISTRATION_REQUIRES_ACCOUNT`` revert lever is off.

Every POST answers with a redirect back to ``<page>#register`` (PRG): a form
with errors is kept in the session for the next GET to show.  The clean
anonymous render carries no CSRF token -- the new-visitor submit only stores a
pending row and emails the typed address, so it is CSRF-exempt -- which keeps
the course page in the anonymous page cache (``core.page_cache``); every
other POST is CSRF-checked here, and any visitor with a session (an error, a
pending confirmation) bypasses that cache by construction.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseBase, HttpResponseRedirect
from django.middleware.csrf import CsrfViewMiddleware
from django.urls import reverse
from django.utils.crypto import get_random_string

from core.countries import ordered_countries
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.pending_registration import PendingCourseRegistration
from courses.registration_wall import offer_requires_approval
from courses.services import cross_sell
from courses.services import registration_flow as flow
from courses.services.invite_links import attribute_invite_referrer
from courses.services.learner_profile_gate import GATE_OK, profile_gate_state

from .registration_form import (
    PROFILE_REVIEW_FIELDS,
    CourseRegistrationForm,
    NewVisitorRegistrationForm,
    authenticated_registration_identity,
    missing_profile_field_names,
    registration_question_fields,
)
from .registration_form import (
    campaign_asks_application as campaign_requires_approval,
)

SESSION_FORM = "registration_form_data"
SESSION_PENDING = "registration_pending_new"
SESSION_FLASH = "registration_flash"
SESSION_COMPLETED = "registration_completed"
#: The legacy anonymous path's own key (gate off): the saved registration.
SESSION_LEGACY_PENDING = "registration_pending"

#: Short-lived cookie carrying ``FLASH_REGISTERED`` from a member POST to its
#: redirect GET without writing ``django_session`` on either request.
FLASH_COOKIE = "_dtc_reg_flash"
FLASH_COOKIE_MAX_AGE = 30

#: Records which session flash a ``GET`` already showed (intake 61a4d1af), so
#: the course family page shows it once without saving the session: popping
#: it was the GET's one write -- an ``UPDATE django_session`` plus the pin's
#: WAL position, prod ``dbp_n=2`` on the redirect after every confirm link.
FLASH_ACK_COOKIE = "_dtc_reg_flash_seen"
#: A session flash older than this is not shown; also the ack cookie's age.
FLASH_SESSION_MAX_AGE = 24 * 3600
_FLASH_ACK_CAPABLE = "_dtc_registration_flash_ack_capable"
_FLASH_ACK = "_dtc_registration_flash_ack"
_FLASH_CONSUMED = "_consumed_registration_cookie"

FLASH_REGISTERED = "registered"
FLASH_CONFIRMED = "confirmed"
FLASH_CONFIRMED_VIA_RESULT = "confirmed_via_result"
FLASH_RESENT = "resent"
FLASH_RESEND_WAIT = "resend_wait"


def registration_is_gated(request: HttpRequest) -> bool:
    """Whether an anonymous visitor must get an account first (spec §8.3).

    With the gate on (default) the account comes from the new visitor's one
    form and its confirm link; with it off, the old anonymous form returns.
    """

    if request.user.is_authenticated:
        return False
    return bool(getattr(settings, "REGISTRATION_REQUIRES_ACCOUNT", True))


def _key(campaign) -> str:
    return str(campaign.pk)


def _session_pop(request, name, campaign):
    store = request.session.get(name) or {}
    if _key(campaign) not in store:
        return None
    value = store.pop(_key(campaign))
    request.session[name] = store
    return value


def _session_get(request, name, campaign):
    if not hasattr(request, "session"):
        return None
    return (request.session.get(name) or {}).get(_key(campaign))


def _session_set(request, name, campaign, value) -> None:
    store = request.session.get(name) or {}
    key = _key(campaign)
    if store.get(key) == value:
        return
    updated = dict(store)
    updated[key] = value
    request.session[name] = updated


def flash_entry(value: str) -> dict[str, Any]:
    """The session form of a flash: its value, an id the ack cookie names, its time."""

    return {"value": value, "id": get_random_string(12), "at": int(time.time())}


def set_flash(request, campaign, value: str) -> None:
    _session_set(request, SESSION_FLASH, campaign, flash_entry(value))


def _flash_value(stored: Any) -> str:
    if isinstance(stored, dict):
        return str(stored.get("value") or "")
    return str(stored or "")


def enable_flash_ack(request: HttpRequest) -> None:
    """Let this ``GET`` show a session flash without saving the session.

    The caller must pass its response to :func:`attach_flash_ack`.
    """

    setattr(request, _FLASH_ACK_CAPABLE, True)


def attach_flash_ack(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    """Set the cookie that marks the flash this response showed as seen."""

    if getattr(request, _FLASH_CONSUMED, False):
        response.delete_cookie(FLASH_COOKIE, path="/")
    ack = getattr(request, _FLASH_ACK, "")
    if ack:
        response.set_cookie(
            FLASH_ACK_COOKIE,
            ack,
            max_age=FLASH_SESSION_MAX_AGE,
            httponly=True,
            samesite="Lax",
            path="/",
            secure=request.is_secure(),
        )
    return response


def _take_session_flash(request, campaign) -> str:
    """The pending session flash for ``campaign``, consumed once.

    A ``GET`` whose view attaches the ack cookie leaves the session as it is
    and remembers the flash's id in the cookie instead; anything else pops
    the flash (a session save), as before.
    """

    if not hasattr(request, "session"):
        return ""
    stored = _session_get(request, SESSION_FLASH, campaign)
    if stored is None:
        return ""
    if (
        isinstance(stored, dict)
        and request.method in ("GET", "HEAD")
        and getattr(request, _FLASH_ACK_CAPABLE, False)
    ):
        ack = f"{_key(campaign)}:{stored.get('id', '')}"
        at = stored.get("at")
        if (
            request.COOKIES.get(FLASH_ACK_COOKIE) == ack
            or not isinstance(at, int)
            or time.time() - at > FLASH_SESSION_MAX_AGE
        ):
            return ""
        setattr(request, _FLASH_ACK, ack)
        return _flash_value(stored)
    return _flash_value(_session_pop(request, SESSION_FLASH, campaign))


def _set_flash_cookie(response: HttpResponse, request: HttpRequest, campaign, value: str) -> None:
    response.set_cookie(
        FLASH_COOKIE,
        f"{_key(campaign)}:{value}",
        max_age=FLASH_COOKIE_MAX_AGE,
        httponly=True,
        samesite="Lax",
        path="/",
        secure=request.is_secure(),
    )


def _read_flash_cookie(request: HttpRequest, campaign) -> str:
    raw = request.COOKIES.get(FLASH_COOKIE, "")
    if raw == f"{_key(campaign)}:{FLASH_CONFIRMED}":
        setattr(request, _FLASH_CONSUMED, True)
        return FLASH_CONFIRMED
    if raw == f"{_key(campaign)}:{FLASH_REGISTERED}":
        return FLASH_REGISTERED
    return ""


def remember_completed(request, campaign, registration) -> None:
    _session_set(request, SESSION_COMPLETED, campaign, registration.pk)


def _member_profile_review(user) -> bool:
    return profile_gate_state(user) != GATE_OK


def _member_form(request, campaign, data=None) -> CourseRegistrationForm:
    return CourseRegistrationForm(
        data,
        campaign=campaign,
        user=request.user,
        profile_review=_member_profile_review(request.user),
    )


def _stored_form_data(request, campaign, kind: str):
    stored = _session_get(request, SESSION_FORM, campaign)
    if not isinstance(stored, dict) or stored.get("kind") != kind:
        return None
    _session_pop(request, SESSION_FORM, campaign)
    return stored.get("data")


def _form_data_for_session(request) -> dict:
    data = {}
    for key in request.POST:
        if key in {"csrfmiddlewaretoken", "action"}:
            continue
        values = request.POST.getlist(key)
        data[key] = values if len(values) > 1 else values[0]
    return data


def _also_open(campaign, registration, request_user=None):
    """Other courses open for registration, with a real start date.

    No application courses, no undated "next cohort" rows; the links keep
    the ``xsell-link`` source so attribution still works.
    """

    from course_management.mail_payloads import normalized_user_email
    from courses.services.learner_state import RegistrationSnapshot

    if isinstance(registration, RegistrationSnapshot):
        if (
            request_user is not None
            and getattr(request_user, "is_authenticated", False)
            and (
                getattr(request_user, "pk", None) == registration.user_id
                or (
                    registration.user_id is None
                    and registration.email_normalized == normalized_user_email(request_user)
                )
            )
        ):
            account = request_user
        else:
            account = None
    else:
        account = registration.user
    items = cross_sell.suggestions(
        campaign,
        user=account,
        email=registration.email_normalized,
    )
    return [item for item in items if item.start_date and item.one_click]


def _start_course_url(campaign) -> str:
    from courses.views.url_utils import canonical_cohort_url_kwargs

    if not campaign.current_course_id:
        return ""
    return reverse("cohort", kwargs=canonical_cohort_url_kwargs(campaign.current_course))


def _self_paced_start_url(
    registration,
    campaign=None,
    user=None,
    *,
    family=None,
    family_first_module_url: str | None = None,
) -> str:
    if registration is None or registration.course_id is not None:
        return ""
    from courses.services import self_paced
    from courses.services.learner_state import RegistrationSnapshot

    if isinstance(registration, RegistrationSnapshot):
        # The shared value holds the enrollment: the same lookup as
        # ``self_paced_enrollment``, with no statement.
        if campaign is None or user is None or not user.is_authenticated:
            return ""
        resolved_family = family if family is not None else self_paced.campaign_family(campaign)
        if resolved_family is None:
            return ""
        from courses.services.learner_state import learner_enrollments

        enrollment = next(
            (
                row
                for row in learner_enrollments(user)
                if row.family_id == resolved_family.pk
                and row.delivery_mode == self_paced.DeliveryMode.SELF_PACED.value
            ),
            None,
        )
        if enrollment is None:
            return ""
        if family_first_module_url is not None:
            if family_first_module_url:
                return family_first_module_url
            if enrollment.identifier:
                return reverse("cohort", args=[resolved_family.slug, enrollment.identifier])
            return ""
        return self_paced.first_module_url(resolved_family, enrollment.course)
    model_enrollment = self_paced.self_paced_enrollment(registration)
    if model_enrollment is None:
        return ""
    return self_paced.first_module_url(model_enrollment.course.course, model_enrollment.course)


def _cohort_label(campaign) -> str:
    cohort = campaign.current_course
    if cohort is None:
        return ""
    return f"the {cohort.identifier} cohort"


def _application_cohort_phrase(campaign) -> str:
    """The application callout's ``" for the 2026 cohort"``.

    Read from the campaign so the callout never names a cohort of its own
    (owner, intake f23cd3c7): the edition it promotes, else its edition label.
    ``""`` when it has neither: the callout then names no cohort.
    """

    label = _cohort_label(campaign)
    if not label:
        edition = (getattr(campaign, "edition_label", "") or "").strip()
        label = f"the {edition}" if edition else ""
    return f" for {label}" if label else ""


def register_heading(campaign) -> str:
    if campaign_requires_approval(campaign):
        return f"Apply for {campaign.title}"
    if campaign.current_course_id is None:
        return "Hear about the next cohort"
    return f"Register for {_cohort_label(campaign)}"


def _course_title(campaign) -> str:
    cohort = campaign.current_course
    if cohort is not None and cohort.course_id:
        return cohort.course.title
    return campaign.title


def _registration_is_application(campaign, registration) -> bool:
    """A done registration is an application when its campaign or cohort asks for approval."""

    if flow.notify_only_sign_up(campaign, registration):
        return False
    return offer_requires_approval(campaign, registration.course or campaign.current_course)


def _done_heading(campaign, registration, flash) -> str:
    title = _course_title(campaign)
    application = _registration_is_application(campaign, registration)
    if not registration.email_confirmed:
        return "Check your inbox to finish registering"
    if registration.status == CourseRegistration.Status.REJECTED:
        return "Application not accepted"
    if application and registration.status == CourseRegistration.Status.PENDING:
        if flash in {FLASH_CONFIRMED, FLASH_CONFIRMED_VIA_RESULT}:
            return f"Thanks, your application for {title} is in"
        return "Application received"
    if application and registration.status == CourseRegistration.Status.APPROVED:
        # CMP e4c81a2: an accepted application says so, not just "registered".
        return "Your application is accepted"
    if flash in {FLASH_CONFIRMED, FLASH_CONFIRMED_VIA_RESULT}:
        return f"Thanks for confirming your email, you're registered for {title}"
    if flash == FLASH_REGISTERED:
        return f"You're registered for {title}"
    return "You are already registered"


def _registration_for_anonymous(request, campaign):
    registration_id = _session_get(request, SESSION_COMPLETED, campaign)
    if not registration_id:
        return None
    return (
        CourseRegistration.objects.filter(pk=registration_id, campaign=campaign)
        .select_related("campaign", "course", "user")
        .first()
    )


def _pending_for_session(request, campaign) -> PendingCourseRegistration | None:
    pending_id = _session_get(request, SESSION_PENDING, campaign)
    if not pending_id:
        return None
    pending = PendingCourseRegistration.objects.filter(pk=pending_id, campaign=campaign).first()
    if not flow.pending_is_usable(pending):
        return None
    return pending


def _legacy_registration(request, campaign):
    registration_id = _session_get(request, SESSION_LEGACY_PENDING, campaign)
    if not registration_id:
        return None
    return (
        CourseRegistration.objects.filter(pk=registration_id, campaign=campaign)
        .select_related("campaign", "course")
        .first()
    )


@dataclass
class PanelState:
    state: str
    heading: str
    form: Any = None
    registration: CourseRegistration | None = None
    pending: PendingCourseRegistration | None = None
    flash: str = ""


#: What the form says for each intent while no cohort is open: its heading,
#: its submit button (one label for both) and the sentence under the heading.
#: courses/registration.js switches the three together when a link names an
#: intent (``#register-<intent>``), so they can never disagree (owner
#: 2026-12-10: a "Start self-paced" heading over a "Notify me" button).
INTENT_LABELS = {
    "self_paced": "Start self-paced",
    "notify": "Notify me about the next cohort",
}
INTENT_SENTENCES = {
    "self_paced": "All course materials are open now. No deadlines, no grading.",
    "notify": "We email you when the next cohort is announced.",
}


def _preset_intent(request, form, form_heading: str = "") -> str:
    """Preset the form's hidden intent and return the intent the form is in.

    ``?intent=`` (a "Start self-paced" / "Notify me about the next cohort"
    link from another page) wins; a page whose own heading is "Start
    self-paced" starts in that intent; otherwise the campaign's default.  A
    bound form keeps what was posted.  ``""`` when the form carries no intent.
    """

    from courses.services.self_paced import INTENT_SELF_PACED, INTENTS

    if form is None or "intent" not in form.fields:
        return ""
    if form.is_bound:
        posted = str(form["intent"].value() or "")
        return posted if posted in INTENTS else ""
    requested = request.GET.get("intent", "") if hasattr(request, "GET") else ""
    if requested in INTENTS:
        form.fields["intent"].initial = requested
    elif form_heading == INTENT_LABELS[INTENT_SELF_PACED]:
        form.fields["intent"].initial = INTENT_SELF_PACED
    initial = str(form.fields["intent"].initial or "")
    return initial if initial in INTENTS else ""


def _signed_in_registration(campaign, user):
    """The reader's registration on ``campaign``, if it still counts.

    Inside a request the shared learner value holds it (no statement); the
    stale-row rule is the flow's own (``existing_registration``).  Read-only:
    registration POSTs keep asking the flow, whose rows they save.
    """

    from core.request_cache import current_memo

    if current_memo() is None:
        return flow.existing_registration(campaign, user=user)
    from courses.services.learner_state import learner_registrations
    from courses.services.self_paced import is_stale_registration

    found = next(
        (row for row in learner_registrations(user) if row.campaign_id == campaign.pk),
        None,
    )
    if found is not None and is_stale_registration(found, campaign):
        return None
    return found


def _panel_state_unpreset(request, campaign) -> PanelState:
    user = request.user
    flash = _take_session_flash(request, campaign)
    if not flash and hasattr(request, "COOKIES"):
        flash = _read_flash_cookie(request, campaign)
    if user.is_authenticated:
        registration = _signed_in_registration(campaign, user)
        if registration is not None:
            if not registration.email_confirmed:
                from courses.registration_confirmation import confirm_existing_member_registration

                confirm_existing_member_registration(registration, user)
            return PanelState(
                "done",
                _done_heading(campaign, registration, flash),
                None,
                registration,
                flash=flash,
            )
        data = _stored_form_data(request, campaign, "member")
        form = _member_form(request, campaign, data)
        if data is not None:
            form.is_valid()
        return PanelState("member", register_heading(campaign), form, flash=flash)
    registration = _registration_for_anonymous(request, campaign)
    if registration is not None:
        return PanelState(
            "done", _done_heading(campaign, registration, flash), None, registration, flash=flash
        )
    if not registration_is_gated(request):
        legacy = _legacy_registration(request, campaign)
        if legacy is not None:
            return PanelState(
                "done", _done_heading(campaign, legacy, flash), None, legacy, flash=flash
            )
        data = _stored_form_data(request, campaign, "anonymous")
        form = CourseRegistrationForm(data, campaign=campaign, user=None)
        if data is not None:
            form.is_valid()
        return PanelState("anonymous_form", register_heading(campaign), form, flash=flash)
    pending = _pending_for_session(request, campaign)
    if pending is not None:
        return PanelState("check_email", "Check your email", None, pending=pending, flash=flash)
    data = (
        _stored_form_data(request, campaign, "new_visitor") if hasattr(request, "session") else None
    )
    form = NewVisitorRegistrationForm(data, campaign=campaign)
    if data is not None:
        form.is_valid()
    return PanelState("new_visitor", register_heading(campaign), form, flash=flash)


def _approval_registration_count(campaign) -> int:
    """Shared registration count for an application campaign's state line.

    Keyed by the page's campaign and current cohort so every Gunicorn worker
    reads it from the course page's manifest batch instead of running a
    per-process ``COUNT(*)`` on cold workers.
    """

    from core.request_cache import current_memo
    from core.shared_public_cache import COURSE_FAMILIES, shared_public_value
    from courses.services.registration_counts import public_course_registration_count

    if campaign.current_course_id is None:
        return 0

    def _count() -> int:
        public_count = public_course_registration_count(campaign)
        return public_count.count if public_count is not None else 0

    if current_memo() is None:
        return _count()
    return shared_public_value(
        "registration-panel-campaign-count",
        _count,
        parts=(campaign.pk, campaign.current_course_id),
        families=COURSE_FAMILIES,
        own_generation=COURSE_FAMILIES,
        ttl=60,
    )


def _state_sentence(campaign, intent: str = "") -> str:
    """The one sentence under the section heading, or ``""`` with nothing to say.

    With no cohort open the form's intent names what happens next.  Otherwise
    the cohort's start and the registered count, then the price -- but never
    the price alone: a lone "Free" under the heading said nothing (owner
    2026-12-10).
    """

    if intent in INTENT_SENTENCES:
        return INTENT_SENTENCES[intent]
    if not campaign_requires_approval(campaign):
        # Owner 2026-12-11: no "Starts ... · N registered · Free" line on the
        # registration card; the hero already says when the cohort starts.
        return ""
    parts = []
    cohort = campaign.current_course
    if cohort is not None and cohort.start_date:
        parts.append(
            f"Starts {cohort.start_date:%b} {cohort.start_date.day}, {cohort.start_date.year}"
        )
    signup_count = _approval_registration_count(campaign)
    if signup_count:
        parts.append(f"{signup_count:,} registered")
    if not parts:
        return ""
    return " · ".join([*parts, "free"])


def _submit_label(campaign, form) -> str:
    """The new visitor's button words (``forms/_signup_form.html``)."""

    if campaign_requires_approval(campaign):
        return "Send application"
    intent = form["intent"].value() if form is not None and "intent" in form.fields else ""
    if intent == "notify":
        return "Notify me about the next cohort"
    if intent == "self_paced":
        return "Start self-paced"
    return "Register"


def registration_panel_context(
    request,
    campaign,
    *,
    page_path: str,
    form_heading: str = "",
    self_paced_start_url: str = "",
    family=None,
    family_first_module_url: str | None = None,
) -> dict:
    """Everything ``courses/_registration_panel.html`` and its states read.

    A course page whose family state names the decision (``courses.course_state``)
    passes its words as ``form_heading`` -- "Join the 2026 cohort", "Start
    self-paced" -- for the form states; ``self_paced_start_url`` is where a
    registration with no cohort to go to (the self-paced path) starts: the done
    state offers "Start module 1" there.
    """

    panel = _panel_state_unpreset(request, campaign)
    form_state = panel.state in {"new_visitor", "member", "anonymous_form"}
    approval = campaign_requires_approval(campaign)
    intent = _preset_intent(request, panel.form, form_heading) if not approval else ""
    # The page's own "Start self-paced" section follows the form's intent, so
    # its heading, sentence and button always say the same thing.
    intent_driven = bool(intent) and form_state and form_heading == INTENT_LABELS["self_paced"]
    if form_heading and form_state and not approval:
        panel.heading = INTENT_LABELS[intent] if intent_driven else form_heading
    form = panel.form
    user = request.user
    registration = panel.registration
    also_open = _also_open(campaign, registration, user) if registration else []
    cross_sell.record_impression(request, campaign, also_open)
    review = isinstance(form, CourseRegistrationForm) and getattr(form, "profile_review", False)
    identity = authenticated_registration_identity(user) if user.is_authenticated else {}
    missing = set(missing_profile_field_names(user)) if user.is_authenticated else set()
    review_fields = []
    if review and form is not None:
        for name in PROFILE_REVIEW_FIELDS:
            if name in form.fields:
                review_fields.append(form[name])
    offer = None
    if (
        registration is not None
        and registration.email_confirmed
        and registration.status != CourseRegistration.Status.REJECTED
        and panel.flash in {FLASH_REGISTERED, FLASH_CONFIRMED}
    ):
        from accounts.services import registration_resource

        offer = registration_resource.offer(request)
    context = {
        "registration_resource_offer": offer,
        "campaign": campaign,
        "registration_state": panel.state,
        "registration_heading": panel.heading,
        "registration_state_sentence": (
            _state_sentence(campaign, intent if form_state else "") if panel.state != "done" else ""
        ),
        # Set when the heading and sentence follow the form's intent: the
        # copy courses/registration.js swaps in for ``#register-<intent>``.
        "registration_intent_copy": (
            [
                {"intent": key, "label": INTENT_LABELS[key], "sentence": INTENT_SENTENCES[key]}
                for key in INTENT_LABELS
            ]
            if intent_driven
            else []
        ),
        # A done registration reads as an application whichever record gates
        # it; the form states keep the campaign's own setting.
        "registration_requires_approval": campaign_requires_approval(campaign)
        or (registration is not None and _registration_is_application(campaign, registration)),
        "registration_application_cohort": _application_cohort_phrase(campaign),
        "registration_page_path": page_path,
        "registration_action": reverse("registration_campaign", args=[campaign.slug]),
        "registration_form": form,
        "registration_submit_label": _submit_label(campaign, form),
        "registration_fineprint": (
            "We email you a link to confirm your address; your "
            f"{'application' if campaign_requires_approval(campaign) else 'registration'} "
            "is complete when you click it. By registering you get a free DataTalks.Club account."
        ),
        "registration": registration,
        "registration_flash": panel.flash,
        "registration_pending": panel.pending,
        "registration_questions": registration_question_fields(form)
        if form is not None and panel.state in {"member", "new_visitor"}
        else [],
        "profile_identity": identity,
        "profile_review": review,
        "profile_missing_fields": [field for field in review_fields if field.name in missing],
        "profile_confirm_fields": [field for field in review_fields if field.name not in missing],
        "registration_login_url": f"{reverse('login')}?next={quote(f'{page_path}#register')}",
        "registration_logout_url": (
            f"{reverse('account_logout')}?next={quote(f'{page_path}#register')}"
        ),
        "registration_start_course_url": _start_course_url(campaign),
        # A "next cohort" registration that started self-paced: "Start module 1".
        "registration_self_paced_start_url": _self_paced_start_url(
            registration,
            campaign,
            request.user,
            family=family,
            family_first_module_url=family_first_module_url,
        ),
        "registration_self_paced_url": self_paced_start_url
        if not campaign.current_course_id
        else "",
        "registration_start_date": (
            campaign.current_course.start_date if campaign.current_course_id else None
        ),
        "registration_also_open": also_open,
        "registration_has_providers": panel.state == "new_visitor"
        and bool(_providers(f"{page_path}#register")),
        # The country combobox's option list (forms/_country_combobox.html).
        "country_options": ordered_countries(),
        # The post-confirmation handoff: a confirmed member who can invite is
        # pointed at the cohort's "Invite friends" page.
        "registration_invite_url": _invite_page_url(user, campaign, panel.state, registration),
        "registration_signed_in_elsewhere": bool(
            registration is not None and not user.is_authenticated and registration.user_id
        ),
    }
    return context


def _invite_page_url(user, campaign, state: str, registration) -> str:
    """The cohort's "Invite friends" page for a member whose registration can invite."""

    if state != "done" or registration is None or not registration.email_confirmed:
        return ""
    if not user.is_authenticated or campaign.current_course_id is None:
        return ""
    from courses.services.invite_links import _can_invite
    from courses.services.learner_state import learner_value_active

    rows: Any = []
    if learner_value_active():
        from courses.services.learner_state import learner_registrations

        rows = learner_registrations(user)
    else:
        from courses.services.viewer_state import viewer_registrations

        rows = viewer_registrations(user)

    # The rows are already loaded for this request; the service's own query
    # would re-read the same row (intake: one primary round trip on every
    # done-state course render).
    inviter = next(
        (
            row
            for row in sorted(rows, key=lambda row: row.pk)
            if row.campaign_id == campaign.pk and _can_invite(row, campaign)
        ),
        None,
    )
    if inviter is None:
        return ""
    cohort = registration.course if registration.course_id else campaign.current_course
    return reverse("cohort_referrals", args=[cohort.course.slug, cohort.identifier])


def _providers(page_path: str):
    from accounts.views.login import get_available_providers

    try:
        return list(get_available_providers(page_path))
    except Exception:  # A provider misconfiguration must not break the course page.
        return []


def _redirect(page_path: str) -> HttpResponse:
    return HttpResponseRedirect(f"{page_path}#register")


def _csrf_failure(request) -> HttpResponseBase | None:
    def _no_response(_request: HttpRequest) -> HttpResponse:  # never called by process_view
        raise AssertionError("CSRF check only")

    def _no_view(*_args: Any, **_kwargs: Any) -> HttpResponse:  # never called by process_view
        raise AssertionError("CSRF check only")

    return CsrfViewMiddleware(_no_response).process_view(request, _no_view, (), {})


def handle_registration_post(
    request: HttpRequest, campaign: RegistrationCampaign, *, page_path: str
):
    """The section's one POST; always answers with a redirect to ``#register``."""

    action = request.POST.get("action", "")
    is_new_visitor_submit = (
        not request.user.is_authenticated and registration_is_gated(request) and action == ""
    )
    if not is_new_visitor_submit:
        failure = _csrf_failure(request)
        if failure is not None:
            return failure

    if not request.user.is_authenticated and registration_is_gated(request):
        if action == "resend":
            pending = _pending_for_session(request, campaign)
            if pending is not None:
                outcome = flow.resend_pending_registration(pending)
                set_flash(
                    request, campaign, FLASH_RESENT if outcome == "sent" else FLASH_RESEND_WAIT
                )
            return _redirect(page_path)
        if action == "change_email":
            _session_pop(request, SESSION_PENDING, campaign)
            return _redirect(page_path)
        visitor_form = NewVisitorRegistrationForm(request.POST, campaign=campaign)
        if not visitor_form.is_valid():
            _session_set(
                request,
                SESSION_FORM,
                campaign,
                {"kind": "new_visitor", "data": _form_data_for_session(request)},
            )
            return _redirect(page_path)
        # The shared onboarding entrance (issue #670): the questionnaire, then
        # the emailed link, then the registration (``onboarding.handlers.course``).
        return _begin_onboarding(
            request, campaign, visitor_form, email=request.POST.get("email", "")
        )

    if request.user.is_authenticated:
        from accounts.services.newsletter_consent import STATE_OFF, newsletter_state
        from core.request_cache import current_memo
        from onboarding import entry as onboarding_entry
        from onboarding.services import member_state

        needs_newsletter_history = (
            newsletter_state(request.user) == STATE_OFF
            and request.user.newsletter_preference_changed_at is None
        )
        state = member_state(
            request.user,
            course_campaign=campaign.slug,
            newsletter_offer=needs_newsletter_history,
        )
        memo = current_memo()
        if (
            memo is not None
            and not state.has_user_registrations
            and not state.has_email_registrations
        ):
            email_norm = flow.normalized(request.user.email or "")
            memo.setdefault(f"courses.viewer_registrations:{request.user.pk}:{email_norm}", [])
        if (
            state.has_campaign_registration
            and flow.existing_registration(campaign, user=request.user) is not None
        ):
            return _redirect(page_path)
        from accounts.signin_phases import timed

        with timed("form"):
            fast_form = _fast_one_click_member_form(
                request.user, campaign, request.POST, state=state
            )
            member_form: CourseRegistrationForm | _FastOneClickMemberForm
            if fast_form is None:
                member_form = _member_form(request, campaign, request.POST)
                form_valid = member_form.is_valid()
            else:
                member_form = fast_form
                form_valid = True
        if not form_valid:
            if "email" in member_form.errors and flow.existing_registration(
                campaign, user=request.user
            ):
                return _redirect(page_path)
            _session_set(
                request,
                SESSION_FORM,
                campaign,
                {"kind": "member", "data": _form_data_for_session(request)},
            )
            return _redirect(page_path)

        if onboarding_entry.needs_questionnaire(request.user):
            # A member without saved questionnaire answers (or a verified
            # address) answers it once; one with both registers below.
            return _begin_onboarding(request, campaign, member_form, email=request.user.email)

        referred_by = _pre_resolve_invite_referrer(request, campaign, request.user)
        flush_invalidations = _batch_learner_invalidation()
        with timed("save"):
            registration, created = flow.save_member_registration(
                member_form,
                request=request,
                source=cross_sell.peek_link_source(request, campaign),
                referred_by=referred_by,
            )
        response = _redirect(page_path)
        if created:
            _apply_link_source(request, campaign, registration, invite_resolved=True)
            if registration.email_confirmed:
                _set_flash_cookie(response, request, campaign, FLASH_REGISTERED)
        flush_invalidations()
        return response

    # The revert lever is off: the old anonymous form.
    form = CourseRegistrationForm(request.POST, campaign=campaign, user=None)
    if not form.is_valid():
        _session_set(
            request,
            SESSION_FORM,
            campaign,
            {"kind": "anonymous", "data": _form_data_for_session(request)},
        )
        return _redirect(page_path)
    from accounts.services.email_verification import has_verified_account_email

    if has_verified_account_email(form.cleaned_data["email"]):
        return _begin_onboarding(request, campaign, form, email=form.cleaned_data["email"])
    registration = flow.save_registration_form(form)
    if registration is None:
        _session_set(
            request,
            SESSION_FORM,
            campaign,
            {"kind": "anonymous", "data": _form_data_for_session(request)},
        )
        return _redirect(page_path)
    flow.record_submitted(registration, request=request)
    _apply_link_source(request, campaign, registration)
    _session_set(request, SESSION_LEGACY_PENDING, campaign, registration.pk)
    set_flash(request, campaign, FLASH_REGISTERED)
    return _redirect(page_path)


_VALID_REGISTRATION_ROLES = frozenset(CourseRegistration.Role.values)


def _checkbox_checked(data: Any, name: str) -> bool:
    """Match ``django.forms.CheckboxInput.value_from_datadict``."""

    value = data.get(name)
    if isinstance(value, str):
        value = value.lower()
    return value not in ("false", "0", "", None, False)


class _FastOneClickMemberForm:
    """Lightweight stand-in for ``CourseRegistrationForm`` on common member POSTs.

    Skips building and deep-copying the 19-field Django ``ModelForm`` (and its
    redundant ``has_newsletter_decision`` / ``viewer_registrations`` reads) on
    non-approval, non-question campaigns when the posted values are valid.
    Invalid submissions fall back to ``CourseRegistrationForm`` so Django
    renders the exact field errors.
    """

    def __init__(
        self,
        campaign: RegistrationCampaign,
        user: Any,
        *,
        profile_review: bool = False,
        fields: dict[str, Any] | None = None,
        cleaned_data: dict[str, Any] | None = None,
    ) -> None:
        self.campaign = campaign
        self.user = user
        self.profile_review = profile_review
        self.fields: dict[str, Any] = dict(fields or {})
        self.cleaned_data: dict[str, Any] = {
            "email": flow.normalized(user.email or ""),
            **(cleaned_data or {}),
        }
        self.errors: dict[str, Any] = {}
        self.instance: CourseRegistration | None = None

    def is_valid(self) -> bool:
        return True

    def save(self, commit: bool = True, *, before_insert=None) -> CourseRegistration:
        from core.countries import region_for_country

        from .registration_form import apply_profile_to_registration, save_registration_user_profile

        registration = self.instance if self.instance is not None else CourseRegistration()
        registration.campaign = self.campaign
        registration.course = self.campaign.current_course
        apply_profile_to_registration(registration, self.user)
        if self.profile_review:
            for field_name in PROFILE_REVIEW_FIELDS:
                if field_name in self.fields:
                    setattr(registration, field_name, self.cleaned_data.get(field_name) or "")
        if "accepted_newsletter" in self.fields:
            registration.accepted_newsletter = bool(self.cleaned_data.get("accepted_newsletter"))
        if "rollover" in self.fields:
            registration.rollover = bool(self.cleaned_data.get("rollover"))
        registration.region = region_for_country(registration.country)
        registration.ukraine_region = ""
        registration.status = CourseRegistration.Status.APPROVED
        registration.user = self.user
        registration.email = self.user.email
        if commit:
            if before_insert is not None:
                before_insert(registration)
            registration.save()
            save_registration_user_profile(self.user, registration, confirmed=self.profile_review)
        return registration


def _fast_one_click_member_form(
    user: Any,
    campaign: RegistrationCampaign,
    data: Any = None,
    *,
    state: Any = None,
) -> _FastOneClickMemberForm | None:
    """Return a lightweight form when the member POST is valid without full ModelForm setup."""

    from accounts.services.newsletter_consent import (
        STATE_OFF,
        UNDECIDED_REGISTRATION_CONSENT_REQUIRED,
        newsletter_state,
    )
    from core.countries import region_for_country
    from courses.genmedia_policy import CAMPAIGN_SLUG
    from courses.registration_questions import campaign_registration_questions
    from courses.services.self_paced import INTENTS

    if campaign.slug == CAMPAIGN_SLUG or campaign_requires_approval(campaign):
        return None
    if not (user.email or "").strip():
        return None
    if state is not None and state.has_campaign_registration:
        # Stale-row reopen uses ``construct_instance`` on the full form.
        return None
    if campaign_registration_questions(campaign):
        return None
    if data is not None and (data.get("heard_from") or data.get("heard_from_other")):
        return None

    fields: dict[str, Any] = {}
    cleaned_data: dict[str, Any] = {}

    if campaign.current_course_id is None:
        if data is None:
            return None
        raw_intent = str(data.get("intent") or "").strip()
        if raw_intent and raw_intent not in INTENTS:
            return None
        fields["rollover"] = True
        fields["intent"] = True
        cleaned_data["rollover"] = _checkbox_checked(data, "rollover")
        cleaned_data["intent"] = raw_intent

    if newsletter_state(user) == STATE_OFF and user.newsletter_preference_changed_at is None:
        if state is None or state.asks_newsletter is None:
            return None
        if state.asks_newsletter:
            if data is None:
                return None
            accepted = _checkbox_checked(data, "accepted_newsletter")
            if UNDECIDED_REGISTRATION_CONSENT_REQUIRED and not accepted:
                return None
            fields["accepted_newsletter"] = True
            cleaned_data["accepted_newsletter"] = accepted

    profile_review = _member_profile_review(user)
    if profile_review:
        if data is None:
            return None
        name = str(data.get("name") or "").strip()
        country = str(data.get("country") or "").strip()
        role = str(data.get("role") or "").strip()
        if not name or len(name) > 255:
            return None
        if not country or not region_for_country(country):
            return None
        if role not in _VALID_REGISTRATION_ROLES:
            return None
        for field_name, value in (("name", name), ("country", country), ("role", role)):
            fields[field_name] = True
            cleaned_data[field_name] = value

    return _FastOneClickMemberForm(
        campaign,
        user,
        profile_review=profile_review,
        fields=fields,
        cleaned_data=cleaned_data,
    )


def _pre_resolve_invite_referrer(
    request: HttpRequest, campaign: RegistrationCampaign, user: Any
) -> CourseRegistration | None:
    """Resolve a remembered ``?ref=`` inviter before the first write (standby)."""

    import time

    from courses.services.invite_links import (
        ATTRIBUTION_WINDOW,
        _eligible_registrations,
        remembered_invite,
    )

    entry = remembered_invite(request, campaign)
    if not isinstance(entry, dict):
        return None
    try:
        inviter_id = int(entry["registration"])
        visited_at = int(entry["at"])
    except (KeyError, TypeError, ValueError):
        return None
    if time.time() - visited_at > ATTRIBUTION_WINDOW.total_seconds():
        return None
    inviter = (
        _eligible_registrations(campaign)
        .filter(pk=inviter_id)
        .only("pk", "user_id", "email_normalized")
        .first()
    )
    if inviter is None:
        return None
    if inviter.user_id is not None and inviter.user_id == getattr(user, "pk", None):
        return None
    if inviter.email_normalized == flow.normalized(getattr(user, "email", "") or ""):
        return None
    return inviter


def _batch_learner_invalidation():
    """Collect the member's cache invalidations; the returned call sends them once.

    The registration row's signals drop the member's Home cache and bump
    their learner-state stamps twice each (now and again on commit): four
    Redis round trips per member POST.  The onboarding confirm path's batch
    (``onboarding.services``) collects them instead and sends one
    ``delete_many`` and one ``set_many``, called here after the registration
    commits.  Flushed after the commit, a reader that cached the
    pre-registration state is still invalidated, so nothing stale survives
    the POST.  If the save raises, the request's end flushes the batch (a
    write may have committed before the error); a flush is idempotent.
    """

    from core.request_cache import on_request_end
    from onboarding.services import _begin_cache_batch, _flush_cache_batch

    _begin_cache_batch()
    on_request_end("courses.registration_post.learner_invalidation", _flush_cache_batch)
    return _flush_cache_batch


def _begin_onboarding(request, campaign, form, *, email: str) -> HttpResponse:
    """Carry the section's valid answers to the onboarding questionnaire."""

    from courses.services.invite_links import remembered_invite
    from onboarding import entry as onboarding_entry

    context: dict[str, Any] = {"campaign": campaign.slug}
    invite = remembered_invite(request, campaign)
    if invite is not None:
        context["ref"] = invite
    source = cross_sell.peek_link_source(request, campaign)
    if source:
        context["source"] = source
    newsletter = (
        form.cleaned_data.get("accepted_newsletter") is True
        if "accepted_newsletter" in form.fields
        else None
    )
    return onboarding_entry.begin(
        request,
        "course",
        context=context,
        answers=flow.answers_payload(form.cleaned_data),
        email=email,
        newsletter=newsletter,
    )


def _apply_link_source(request, campaign, registration, *, invite_resolved: bool = False) -> None:
    link_source = cross_sell.pop_link_source(request, campaign)
    if link_source and registration.source != link_source:
        registration.source = link_source
        registration.save(update_fields=["source"])
    if invite_resolved:
        # The inviter was already resolved before the registration INSERT; only
        # consume the session entry here without re-querying the primary.
        from courses.services.invite_links import SESSION_KEY as INVITE_SESSION_KEY

        remembered = request.session.get(INVITE_SESSION_KEY)
        key = str(campaign.pk)
        if isinstance(remembered, dict) and key in remembered:
            updated = dict(remembered)
            updated.pop(key, None)
            request.session[INVITE_SESSION_KEY] = updated
        return
    # A personal invite link (?ref=) seen earlier in this session credits its
    # inviter (courses.services.invite_links).
    attribute_invite_referrer(request, registration)
