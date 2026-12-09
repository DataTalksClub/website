"""The categorized Downloads catalogue and its download form (intake 97facc21).

``/downloads`` lists every published worksheet (``downloads/<slug>.yaml`` in
the content repository) grouped by its ``category``; ``/downloads/<slug>`` is
one resource's page: a preview drawn from the same record as the PDF, and the
form that hands out the file.  The spec is
``_docs/design/specs/downloads-catalog.md``.

A resource's course (its ``course_slug``) is independent of its category, and
optional.  Everything the form offers is resolved here, on the server, from
the resource alone:

* the course fields and the "Add me to the next cohort of <course>" box only
  while the course's family has an eligible next cohort
  (:func:`next_cohort_offer`); the box is then ticked by default and may be
  cleared;
* otherwise the email address only, the one field the file and the
  newsletter confirmation need;
* "Subscribe to the newsletter", always unticked and required.

Nothing the browser posts names a course, a campaign or a cohort, and a box
the page did not draw is never read.

A valid submit registers only through the course form's own service
(``courses.services.registration_flow.start_pending_registration``): a
pending registration completed by the emailed confirmation link.  The
newsletter goes through the existing double opt-in
(``accounts.services.course_interest``) unless that registration's own
confirmation already carries it.

First touch (intake 223bd9d8, ``courses.services.email_verification``): the
file waits for the address's confirmation click like an event seat or a
course registration.  The reply's signed link names the resource and the
address's verification row (never the address itself) and serves the file
only once that address is confirmed -- at once for an address confirmed
before, otherwise after the click in the one email this form sends (the
registration's link, or the newsletter's, which confirms the address too).
The link expires after :data:`FILE_TOKEN_MAX_AGE` seconds.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from django import forms
from django.core import signing
from django.utils import timezone
from django.utils.text import slugify

logger = logging.getLogger(__name__)

#: How long a "Download the PDF" link works: as long as the confirmation
#: links the form sends (the pending registration's and the newsletter's).
FILE_TOKEN_MAX_AGE = 7 * 24 * 60 * 60
FILE_TOKEN_SALT = "dtc.downloads.file.v2"
OTHER_CATEGORY = "Other downloads"
NEWSLETTER_LABEL = "Subscribe to the newsletter"
NEWSLETTER_HELP = "DataTalks.Club Weekly: one email a week. You can unsubscribe anytime."
NEWSLETTER_REQUIRED = "Tick this box to get the download."
ALREADY_REGISTERED = "You have already registered for this course."
DOWNLOAD_SOURCE = "download"


@dataclass(frozen=True)
class Resource:
    """One published worksheet as the catalogue shows it."""

    slug: str
    title: str
    lead: str
    eyebrow: str
    category: str
    course_slug: str
    course_title: str
    record: dict[str, Any]

    @property
    def category_label(self) -> str:
        return self.category or OTHER_CATEGORY

    @property
    def category_anchor(self) -> str:
        return slugify(self.category_label)

    @property
    def path(self) -> str:
        return f"/downloads/{self.slug}"

    @property
    def modules(self) -> list[dict[str, Any]]:
        return list(self.record.get("modules") or [])


@dataclass(frozen=True)
class Category:
    label: str
    anchor: str
    resources: tuple[Resource, ...]


@dataclass(frozen=True)
class CohortOffer:
    """The registration the "next cohort" box would make."""

    campaign: Any
    course_title: str

    @property
    def label(self) -> str:
        return f"Add me to the next cohort of {self.course_title}"


def _visible_families() -> dict[str, str]:
    from courses.models import Course

    return dict(Course.objects.filter(visible=True).values_list("slug", "title"))


def _resource(record: dict[str, Any], families: dict[str, str]) -> Resource:
    course_slug = str(record.get("course_slug") or "")
    course_title = families.get(course_slug, "")
    return Resource(
        slug=str(record["slug"]),
        title=str(record.get("title") or ""),
        lead=str(record.get("lead") or ""),
        eyebrow=str(record.get("eyebrow") or ""),
        category=str(record.get("category") or ""),
        # An orphan course slug (no visible family) is no course at all.
        course_slug=course_slug if course_title else "",
        course_title=course_title,
        record=record,
    )


def resources() -> tuple[Resource, ...]:
    """Every published worksheet, by title."""

    from content import catalogue

    families = _visible_families()
    return tuple(
        sorted(
            (_resource(dict(record), families) for record in catalogue.download_worksheets()),
            key=lambda resource: (resource.title.casefold(), resource.slug),
        )
    )


def resource(slug: str) -> Resource | None:
    from content import catalogue

    record = catalogue.download_worksheet(slug)
    if record is None:
        return None
    return _resource(dict(record), _visible_families())


def categories() -> tuple[Category, ...]:
    """The catalogue grouped by category label; uncategorized resources last."""

    groups: dict[str, list[Resource]] = {}
    for item in resources():
        groups.setdefault(item.category, []).append(item)
    ordered = sorted(groups, key=lambda label: (label == "", label.casefold()))
    return tuple(
        Category(
            label=groups[label][0].category_label,
            anchor=groups[label][0].category_anchor,
            resources=tuple(groups[label]),
        )
        for label in ordered
    )


def next_cohort_offer(item: Resource, *, today=None) -> CohortOffer | None:
    """The eligible next cohort of the resource's course, or ``None``.

    Eligible: the family's active campaign (``family_registration``) that does
    not ask for an application, promoting either no edition yet ("the next
    cohort") or a live edition that has not started.  A running, finished or
    self-paced edition is never offered as "the next cohort".
    """

    from courses.models import Course
    from courses.services.registration_campaigns import family_registration
    from courses.services.registration_flow import campaign_requires_approval
    from courses.views.family_primary_action import cohort_is_upcoming

    if not item.course_slug:
        return None
    family = Course.objects.filter(slug=item.course_slug, visible=True).first()
    if family is None:
        return None
    campaign = family_registration(family).campaign
    if campaign is None or not campaign.is_active or campaign_requires_approval(campaign):
        return None
    cohort = campaign.current_course
    today = today or timezone.localdate()
    if cohort is not None and not cohort_is_upcoming(cohort, today):
        return None
    return CohortOffer(campaign=campaign, course_title=family.title)


# --- the form --------------------------------------------------------------------------


def _download_fields(form: forms.BaseForm, offer: CohortOffer | None) -> None:
    """The two boxes, appended after the contact fields."""

    if offer is not None:
        form.fields["enroll"] = forms.BooleanField(
            label=offer.label,
            required=False,
            initial=True,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        )
    form.fields["newsletter"] = forms.BooleanField(
        label=NEWSLETTER_LABEL,
        required=True,
        initial=False,
        help_text=NEWSLETTER_HELP,
        error_messages={"required": NEWSLETTER_REQUIRED},
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )


class ContactDownloadForm(forms.Form):
    """A resource without an eligible cohort: the email address only.

    The address is the one thing the newsletter's confirmation needs; nothing
    else would be used, so nothing else is asked.
    """

    email = forms.EmailField(
        label="Email",
        max_length=254,
        widget=forms.EmailInput(attrs={"class": "form-control", "autocomplete": "email"}),
    )

    def __init__(self, *args, offer: CohortOffer | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.already_registered = False
        _download_fields(self, None)

    def clean_email(self) -> str:
        from accounts.services import course_interest

        try:
            return course_interest.normalized_email(self.cleaned_data["email"])
        except course_interest.SignupRefused as error:
            raise forms.ValidationError("Enter a valid email address.") from error


def _registration_form_class():
    from courses.views.registration_form import NewVisitorRegistrationForm

    class CourseDownloadForm(NewVisitorRegistrationForm):
        """The course page's new-visitor form, the same fields and validation.

        Its own newsletter box is the download's "Subscribe to the newsletter"
        box (the same consent the course page asks for), so the registration
        form's copy is fed from it and never drawn.  An address that already
        registered for the course still gets the file: the registration is
        simply not made again.
        """

        def __init__(self, *args, offer: CohortOffer, **kwargs):
            data = kwargs.get("data") if "data" in kwargs else (args[0] if args else None)
            if data is not None:
                data = data.copy()
                data["accepted_newsletter"] = "on" if data.get("newsletter") else ""
                if "data" in kwargs:
                    kwargs["data"] = data
                else:
                    args = (data, *args[1:])
            kwargs["campaign"] = offer.campaign
            super().__init__(*args, **kwargs)
            self.already_registered = False
            self.fields.pop("accepted_nebius_sharing", None)
            # Fed from the visible box, which reports a missing tick itself.
            self.fields["accepted_newsletter"].widget = forms.HiddenInput()
            self.fields["accepted_newsletter"].required = False
            _download_fields(self, offer)

        def clean_email(self) -> str:
            try:
                return str(super().clean_email())
            except forms.ValidationError as error:
                if error.messages != [ALREADY_REGISTERED]:
                    raise
                from courses.views.registration_form import normalized_registration_email

                self.already_registered = True
                return str(normalized_registration_email(self.cleaned_data["email"]))

        def clean_accepted_newsletter(self) -> bool:
            # The visible "Subscribe to the newsletter" box reports the error.
            return bool(self.cleaned_data.get("accepted_newsletter"))

    return CourseDownloadForm


def download_form(item: Resource, data=None, *, offer: CohortOffer | None = None):
    """The form for ``item``: the course's registration fields, or the email only."""

    if offer is None:
        return ContactDownloadForm(data=data)
    return _registration_form_class()(data=data, offer=offer)


def visible_fields(form) -> list:
    """The contact fields in order, without the two boxes or hidden inputs."""

    return [
        field
        for field in form
        if field.name not in {"enroll", "newsletter"} and not field.is_hidden
    ]


# --- a valid submission ------------------------------------------------------------------


class SubmitRefused(ValueError):
    """``str()`` is ``rate_limited``."""


@dataclass(frozen=True)
class Outcome:
    file_token: str
    #: Whether the address is confirmed, so the link serves the file now.
    file_ready: bool
    #: ``pending`` (a confirmation email is on its way), ``registered``
    #: (the address was confirmed before), ``already`` or ``""`` (not asked).
    registration: str
    #: ``pending`` while the newsletter waits on a confirmation email,
    #: ``with_registration`` when the registration's confirmation carries it.
    newsletter: str


def _interest_download(item: Resource):
    from accounts.services.course_interest import CourseDownload

    return CourseDownload(
        slug=item.slug,
        title=item.title,
        lead=item.lead,
        pdf_path=item.path,
        course_slug=item.course_slug,
        course_title=item.course_title,
    )


def submit(item: Resource, form, *, offer: CohortOffer | None, now=None) -> Outcome:
    """Act on a valid ``form``; raise :class:`SubmitRefused` when rate limited."""

    from accounts.services import course_interest

    now = now or timezone.now()
    email = str(form.cleaned_data["email"])
    enroll = bool(
        offer is not None and form.cleaned_data.get("enroll") and not form.already_registered
    )
    registration = "already" if offer is not None and form.already_registered else ""
    newsletter = "pending"
    admitted = False
    try:
        if enroll:
            from courses.services.registration_flow import start_pending_registration

            assert offer is not None
            course_interest._admit(email)
            admitted = True
            cleaned = {**form.cleaned_data, "accepted_newsletter": True}
            raw_email = str(form.data.get("email") or email).strip()
            pending = start_pending_registration(offer.campaign, raw_email, cleaned, now=now)
            if pending.completed_at is None:
                registration = "pending"
                # The registration's confirm click records the ticked box as
                # confirmed consent (registration_flow._apply_newsletter).
                newsletter = "with_registration"
            else:
                # Confirmed earlier: registered at once, and the box was not
                # taken as consent, so the newsletter asks on its own.
                registration = "registered"
        if newsletter == "pending":
            course_interest.submit(
                _interest_download(item), email=email, consent=True, now=now, admit=not admitted
            )
    except course_interest.SignupRefused as refused:
        raise SubmitRefused(str(refused)) from refused
    logger.info(
        "download_submitted",
        extra={
            "download_slug": item.slug,
            "course_slug": item.course_slug,
            "registration": registration,
            "newsletter": newsletter,
            "email_ref": course_interest.email_ref(email),
        },
    )
    address_id, ready = _address_state(email)
    return Outcome(file_token(item.slug, address_id), ready, registration, newsletter)


def _address_state(email: str) -> tuple[int, bool]:
    """The address's verification row id and whether it is confirmed."""

    from django.db import transaction

    from courses.services import email_verification

    with transaction.atomic():
        row = email_verification.lock_address(email)
    return row.pk, row.confirmed_at is not None


def file_token(slug: str, address_id: int) -> str:
    return signing.dumps({"s": slug, "a": address_id}, salt=FILE_TOKEN_SALT, compress=True)


def file_token_payload(token: object) -> tuple[str, int | None]:
    """``(slug, address id)`` of a fresh token, else ``("", None)``."""

    if not isinstance(token, str) or not token or len(token) > 200:
        return "", None
    try:
        payload = signing.loads(token, salt=FILE_TOKEN_SALT, max_age=FILE_TOKEN_MAX_AGE)
    except signing.BadSignature:
        return "", None
    if not isinstance(payload, dict):
        return "", None
    slug, address_id = payload.get("s"), payload.get("a")
    if not isinstance(slug, str) or not isinstance(address_id, int):
        return "", None
    return slug, address_id


def address_confirmed(address_id: int | None) -> bool:
    from courses.models.email_verification import EmailVerification

    if address_id is None:
        return False
    return EmailVerification.objects.filter(pk=address_id, confirmed_at__isnull=False).exists()


def file_token_for_email(slug: str, email: str) -> str:
    """A link for an address its confirmation click just proved."""

    address_id, _ready = _address_state(email)
    return file_token(slug, address_id)
