"""The Resources catalogue and its download form (intakes 97facc21, a4b29400).

``/resources`` lists every published worksheet (``downloads/<slug>.yaml`` in
the content repository) grouped by its ``category``; ``/resources/<slug>`` is
one resource's page: its lead, what is inside, a small crop of the real
worksheet (:func:`sample_image`) and the form that hands out the file. The spec is
``_docs/design/specs/downloads-catalog.md``.

A resource's course (its ``course_slug``) is independent of its category, and
optional.  Everything the form offers is resolved here, on the server, from
the resource alone:

* the course registration contact fields on every resource;
* the "Add me to the next cohort of <course>" box while the course has
  an eligible offer (:func:`next_cohort_offer`), ticked by default and optional;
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
form's reply never carries the file.  An anonymous submit gets one email and
a "check your inbox" page, even for an address confirmed on another visit:
typing an address proves nothing about who typed it.  The file is handed
over only

* on the page the emailed link opens -- the cohort registration's
  (``registration_pending_confirm_view``, the pending row keeps the download
  slug) or the newsletter's (``course_interest_confirm``), each of which
  confirms the address; or
* at once to a signed-in member whose account address is the typed one and
  is already confirmed (a click on one of our links, not a provider login).

The signed link names the resource and the address's verification row (never
the address itself), is minted only on those two paths, and expires after
:data:`FILE_TOKEN_MAX_AGE` seconds.
"""

from __future__ import annotations

import functools
import logging
from dataclasses import dataclass
from typing import Any

from django import forms
from django.core import signing
from django.db import DEFAULT_DB_ALIAS
from django.utils import timezone
from django.utils.text import slugify

from content import resource_page_settings

logger = logging.getLogger(__name__)

#: How long a "Download the PDF" link works: as long as the confirmation
#: links the form sends (the pending registration's and the newsletter's).
FILE_TOKEN_MAX_AGE = 7 * 24 * 60 * 60
#: v3 retires every link the form's reply minted before intake 223bd9d8's
#: gate fix (those were keyed to a typed address alone).
FILE_TOKEN_SALT = "dtc.downloads.file.v3"
OTHER_CATEGORY = "Other resources"
#: The static crops of the real worksheets (``scripts/build_resource_samples.py``).
SAMPLE_DIRECTORY = "accounts/resources"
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
    page_lead: str
    inside: list[str]
    preview_image: str | None
    preview_alt: str
    has_custom_target: bool

    @property
    def category_label(self) -> str:
        return self.category or OTHER_CATEGORY

    @property
    def category_anchor(self) -> str:
        return slugify(self.category_label)

    @property
    def path(self) -> str:
        return f"/resources/{self.slug}"

    @property
    def modules(self) -> list[dict[str, Any]]:
        return list(self.record.get("modules") or [])

    @property
    def sample(self) -> SampleImage | None:
        return sample_image(self.slug) if self.preview_image is None else None


@dataclass(frozen=True)
class SampleImage:
    """A static crop of the real worksheet: its static path, URL and pixel size.

    ``url`` is resolved here, where a failure can be caught, so templates never
    hand a runtime value to ``{% static %}``.
    """

    path: str
    url: str
    width: int
    height: int


@functools.lru_cache(maxsize=64)
def sample_image(slug: str) -> SampleImage | None:
    """The worksheet's crop when ``scripts/build_resource_samples.py`` drew one.

    The crop is a static asset drawn from the actual PDF, so a resource
    without one simply shows none.  Looked up once per process.
    """

    from django.contrib.staticfiles import finders
    from django.contrib.staticfiles.storage import staticfiles_storage
    from PIL import Image

    path = f"{SAMPLE_DIRECTORY}/{slug}.webp"
    found = finders.find(path)
    if not found or isinstance(found, list):
        return None
    try:
        with Image.open(found) as image:
            width, height = image.size
    except OSError:
        return None
    try:
        url = staticfiles_storage.url(path)
    except Exception:
        # A crop missing from the built manifest costs the page its sample,
        # never the render (same reasoning as Testimonial.portrait_url).
        logger.warning("Resource sample could not be resolved.", extra={"sample_path": path})
        return None
    return SampleImage(path=path, url=url, width=width, height=height)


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


def _resource(
    record: dict[str, Any], families: dict[str, str], overrides: dict[str, Any]
) -> Resource:
    page = resource_page_settings.page_metadata(record, overrides)
    course_slug = str(page["course_slug"])
    course_title = families.get(course_slug, "")
    title = str(page["title"])
    return Resource(
        slug=str(record["slug"]),
        title=title,
        lead=str(record.get("lead") or ""),
        eyebrow=str(record.get("eyebrow") or ""),
        category=str(page["category"]),
        # An orphan course slug (no visible family) is no course at all.
        course_slug=course_slug if course_title else "",
        course_title=course_title,
        record=record,
        page_lead=page["page_lead"],
        inside=page["inside"],
        preview_image=overrides.get("preview_image"),
        preview_alt=page["preview_alt"],
        has_custom_target=bool(page["target_url"]),
    )


def resources() -> tuple[Resource, ...]:
    """Every published worksheet, by title."""

    from content import catalogue

    families = _visible_families()
    overlays = resource_page_settings.resource_overrides()
    return tuple(
        sorted(
            (
                _resource(dict(record), families, overlays.get(str(record["slug"]), {}))
                for record in catalogue.download_worksheets()
            ),
            key=lambda resource: (resource.title.casefold(), resource.slug),
        )
    )


def resource(slug: str) -> Resource | None:
    from content import catalogue

    record = catalogue.download_worksheet(slug)
    if record is None:
        return None
    return _resource(
        dict(record), _visible_families(), resource_page_settings.resource_override(slug)
    )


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

        def __init__(self, *args, offer: CohortOffer | None, **kwargs):
            data = kwargs.get("data") if "data" in kwargs else (args[0] if args else None)
            if data is not None:
                data = data.copy()
                data["accepted_newsletter"] = "on" if data.get("newsletter") else ""
                if "data" in kwargs:
                    kwargs["data"] = data
                else:
                    args = (data, *args[1:])
            kwargs["campaign"] = offer.campaign if offer is not None else None
            super().__init__(*args, **kwargs)
            self.already_registered = False
            self.fields["name"].help_text = ""
            # The download asks one cohort question, its own "Add me to the
            # next cohort" box.  The campaign's "Do you want to be enrolled
            # in the next cohort?" (``rollover``, defaulted on when absent)
            # and its per-course questions are never drawn here (spec:
            # downloads-catalog.md), or the form shows the question twice.
            from courses.registration_questions import REGISTRATION_QUESTION_KEYS

            for name in ("rollover", *REGISTRATION_QUESTION_KEYS):
                self.fields.pop(name, None)
            # A worksheet has no certificate: the course form's "As it should
            # appear on your certificate." hint does not apply here.
            if "name" in self.fields:
                self.fields["name"].help_text = ""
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
    """Use the course registration contact fields even without a cohort offer."""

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
    #: A file link, only for a signed-in member who owns the confirmed
    #: address; ``""`` otherwise (the file comes from the emailed link).
    file_token: str
    file_ready: bool
    #: ``pending`` (a confirmation email is on its way), ``registered``
    #: (a signed-in member's confirmed address), ``already`` or ``""``.
    registration: str
    #: ``pending`` while the newsletter waits on a confirmation email,
    #: ``with_registration`` when the registration's confirmation carries it.
    newsletter: str


def _interest_download(item: Resource):
    from accounts.services.course_interest import CourseDownload

    return CourseDownload(
        slug=item.slug,
        title=item.title,
        lead=item.page_lead,
        pdf_path=item.path,
        course_slug=item.course_slug,
        course_title=item.course_title,
    )


def viewer_owns_confirmed_address(viewer, email: str) -> bool:
    """A signed-in member typed their own account address, confirmed before.

    Confirmed means a click on one of our links (``email_verification``); a
    provider-verified login alone is not that proof.
    """

    from courses.services import email_verification

    if viewer is None or not getattr(viewer, "is_authenticated", False):
        return False
    own = email_verification.normalized(str(getattr(viewer, "email", "") or ""))
    return (
        bool(own)
        and own == email_verification.normalized(email)
        and (email_verification.is_confirmed(own))
    )


def submit(item: Resource, form, *, offer: CohortOffer | None, viewer=None, now=None) -> Outcome:
    """Act on a valid ``form``; raise :class:`SubmitRefused` when rate limited.

    One email per anonymous submit, whose click hands over the file: the
    cohort registration's link when the box is ticked, else the newsletter's.
    """

    from accounts.services import course_interest

    now = now or timezone.now()
    email = str(form.cleaned_data["email"])
    proven = viewer_owns_confirmed_address(viewer, email)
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
            pending = start_pending_registration(
                offer.campaign,
                raw_email,
                cleaned,
                now=now,
                always_send=not proven,
                download_slug=item.slug,
            )
            if pending.completed_at is not None:
                # A signed-in member's confirmed address: registered at once,
                # and the box was not taken as consent, so the newsletter
                # asks on its own.
                registration = "registered"
            else:
                registration = "pending"
                if pending.last_sent_at == now:
                    # Its link carries the ticked box as confirmed consent
                    # (registration_flow._apply_newsletter) and the file.
                    newsletter = "with_registration"
                # Else the row's send cap is spent: the newsletter's email is
                # the one this submit sends; its click confirms the address,
                # completes the registration and hands over the file.
        if newsletter == "pending":
            from courses.views.registration_form import NEW_VISITOR_PROFILE_FIELDS

            course_interest.submit(
                _interest_download(item),
                email=email,
                consent=True,
                now=now,
                admit=not admitted,
                contact_details={
                    field: str(form.cleaned_data.get(field) or "")
                    for field in NEW_VISITOR_PROFILE_FIELDS
                },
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
            "file_ready": proven,
            "email_ref": course_interest.email_ref(email),
        },
    )
    token = file_token_for_email(item.slug, email) if proven else ""
    return Outcome(token, proven, registration, newsletter)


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
    # The file can be requested on a different device immediately after confirmation.
    return (
        EmailVerification.objects.using(DEFAULT_DB_ALIAS)
        .filter(pk=address_id, confirmed_at__isnull=False)
        .exists()
    )


def file_token_for_email(slug: str, email: str) -> str:
    """A link for an address a click (or the signed-in owner) just proved.

    Callers mint it only on those proofs; never for a typed address.
    """

    address_id, _ready = _address_state(email)
    return file_token(slug, address_id)


def file_url_for_proven_email(slug: str, email: str) -> str:
    """The file's link for a confirmation page, or ``""`` when there is none."""

    from django.conf import settings
    from django.urls import reverse
    from django.utils.http import urlencode

    if not slug or not email or not getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False):
        return ""
    if resource(slug) is None:
        return ""
    token = file_token_for_email(slug, email)
    return f"{reverse('download_file', args=[slug])}?{urlencode({'token': token})}"
