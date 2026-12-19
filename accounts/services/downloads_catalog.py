"""The Resources catalogue and its download flow (intakes 97facc21, a4b29400, 2026-12-10 UX).

``/resources`` lists every published worksheet (``downloads/<slug>.yaml`` in
the content repository) grouped by its ``category``; ``/resources/<slug>`` is
one resource's page:

* Hero with title, lede, four auto-computed fact pills ("Printable PDF",
  "N concepts", "M checks", "Free"), one "Get the PDF" CTA and the course's
  illustration.
* Preview of the first two blocks as real page text with tick boxes and the
  mini task.
* "Inside the PDF": auto-computed counts plus a numbered list of every block
  title.
* "Use it like this": the worksheet's three steps.
* Sticky "Get the PDF" card with all 12 states across signed-out, signed-in,
  missing profile field, preparing, download started, repeat visit, and error
  outcomes.

Signed-out visitors are offered Google/GitHub/Slack sign-in first (which
returns and downloads the PDF immediately), with a folded email-only form
below (optional newsletter box) that sends one confirmation email and shows
"Check your inbox" inline on the page.

Signed-in members see their email, any missing required profile fields (if
applicable), optional unticked cohort/newsletter checkboxes (only when
applicable and on first download), and a "Get the PDF" button that records
the :class:`~accounts.models.ResourceDownload` row (shown in Account Settings
under Downloads) and starts the download immediately.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from django import forms
from django.core import signing
from django.db import DEFAULT_DB_ALIAS, IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.http import urlencode
from django.utils.text import slugify

from content import resource_page_settings
from core.db_router import replica_reads
from core.ttl_cache import MonotonicTTLCache, TieredTTLCache

logger = logging.getLogger(__name__)

#: The catalogue metadata the settings Downloads section re-reads on every
#: GET (the visible families for course titles, the page overrides for
#: titles): two small indexed reads behind the YAML catalogue the content
#: layer already caches.  Both change only through model writes, which clear
#: the window at once through the registered labels (``core.ttl_cache``).
_VISIBLE_FAMILIES_CACHE: MonotonicTTLCache[str, dict[str, str]] = MonotonicTTLCache(
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset({"courses.course"}),
)
_RESOURCE_OVERRIDES_CACHE: TieredTTLCache[str, dict[str, Any]] = TieredTTLCache(
    "accounts:downloads:resource-overrides",
    ttl_seconds=60.0,
    shared_ttl_seconds=300.0,
    invalidated_by_labels=frozenset({"content.resourcepagesettings"}),
)
#: The next-cohort offer per course slug: campaign id plus the display fields
#: the resource card renders.  The offer changes only when a campaign, cohort
#: or family changes, so a short shared entry removes the per-GET family +
#: cohorts + campaigns round trips (prod 13 Dec 2026: 3-4 replica statements,
#: ~200 ms on the p95 miss) while model writes still clear it at once.
_OFFER_CACHE: TieredTTLCache[str, dict[str, Any]] = TieredTTLCache(
    "accounts:downloads:next-offer",
    ttl_seconds=60.0,
    shared_ttl_seconds=300.0,
    invalidated_by_labels=frozenset(
        {"courses.course", "courses.cohort", "courses.registrationcampaign"}
    ),
)

#: How long a "Download the PDF" link works: as long as the confirmation
#: links the form sends (the pending registration's and the newsletter's).
FILE_TOKEN_MAX_AGE = 7 * 24 * 60 * 60
#: v3 retires every link the form's reply minted before intake 223bd9d8's
#: gate fix (those were keyed to a typed address alone).
FILE_TOKEN_SALT = "dtc.downloads.file.v3"
OTHER_CATEGORY = "Other resources"
#: How many of the worksheet's blocks the resource page prints in full.
PREVIEW_BLOCKS = 2
NEWSLETTER_LABEL = "Subscribe to the newsletter"
NEWSLETTER_HELP = "DataTalks.Club Weekly: one email a week. You can unsubscribe anytime."
NEWSLETTER_REQUIRED = "Tick this box to get the download."
ALREADY_REGISTERED = "You have already registered for this course."
DOWNLOAD_SOURCE = "download"

#: Required member profile fields checked before one-click download.
REQUIRED_PROFILE_FIELDS = ("name", "country", "role")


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
    def how_to(self) -> list[str]:
        return list(self.record.get("how_to") or [])

    @property
    def check_count(self) -> int:
        """Every checklist item of the worksheet, over all its blocks."""

        return sum(len(module.get("checks") or []) for module in self.modules)

    @property
    def task_count(self) -> int:
        """Every mini task of the worksheet, over all its blocks."""

        return sum(1 for module in self.modules if module.get("task"))

    @property
    def fact_pills(self) -> list[str]:
        """Four fact pills computed from the worksheet."""

        concept_count = len(self.modules)
        check_count = self.check_count
        concepts = f"{concept_count} concept" if concept_count == 1 else f"{concept_count} concepts"
        checks = f"{check_count} check" if check_count == 1 else f"{check_count} checks"
        kind = "Resource" if self.has_custom_target else "Printable PDF"
        return [kind, concepts, checks, "Free"]

    @property
    def preview_blocks(self) -> list[dict[str, Any]]:
        """The first blocks, whole, as the PDF prints them."""

        return [
            {"number": f"{number:02d}", **module}
            for number, module in enumerate(self.modules[:PREVIEW_BLOCKS], start=1)
        ]

    @property
    def toc_blocks(self) -> list[dict[str, Any]]:
        """Every block title with its check and task counts, computed from the worksheet."""

        rows = []
        for number, module in enumerate(self.modules, start=1):
            checks = len(module.get("checks") or [])
            has_task = bool(module.get("task"))
            parts = [f"{checks} check" if checks == 1 else f"{checks} checks"]
            if has_task:
                parts.append("1 task")
            rows.append(
                {
                    "number": number,
                    "title": str(module.get("title") or ""),
                    "meta": ", ".join(parts),
                }
            )
        return rows

    @property
    def illustration_slug(self) -> str:
        """The linked course family slug for the hero illustration, or empty."""

        return self.course_slug


@dataclass(frozen=True)
class Category:
    label: str
    anchor: str
    resources: tuple[Resource, ...]


@dataclass(frozen=True)
class CohortOffer:
    """The registration the "next cohort" box or link would make."""

    campaign: Any
    course_title: str
    course_slug: str = ""
    start_date_label: str = ""
    course_url: str = ""
    register_url: str = ""

    @property
    def label(self) -> str:
        return f"Add me to the next cohort of {self.course_title}"

    @property
    def help_text(self) -> str:
        if self.start_date_label:
            return f"It starts {self.start_date_label} and it's free."
        return "It's free."


def _visible_families() -> dict[str, str]:
    from courses.models import Course

    def _read() -> dict[str, str]:
        with replica_reads():
            return dict(Course.objects.filter(visible=True).values_list("slug", "title"))

    return _VISIBLE_FAMILIES_CACHE.get_or_compute("visible", _read)


def _cached_resource_overrides() -> dict[str, Any]:
    return _RESOURCE_OVERRIDES_CACHE.get_or_compute(
        "overrides", resource_page_settings.resource_overrides
    )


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
        preview_image=overrides.get("preview_image"),
        preview_alt=page["preview_alt"],
        has_custom_target=bool(page["target_url"]),
    )


def resources() -> tuple[Resource, ...]:
    """Every published worksheet, by title."""

    from content import catalogue

    families = _visible_families()
    overrides = _cached_resource_overrides()
    return tuple(
        sorted(
            (
                _resource(dict(record), families, overrides.get(str(record["slug"]), {}))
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
    return _resource(dict(record), _visible_families(), _cached_resource_overrides().get(slug, {}))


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


def _build_offer_config(course_slug: str) -> dict[str, Any]:
    """The cached offer inputs for ``course_slug`` (campaign id + display fields).

    Slow-changing course/campaign configuration only: the per-request ``today``
    check stays outside the cache so midnight rollover needs no invalidation.
    Read from the standby: a POST's config lookup must not pay a primary round
    trip before its first write.
    """

    from courses.models import Course
    from courses.services.registration_campaigns import family_registration
    from courses.services.registration_flow import campaign_requires_approval

    with replica_reads():
        family = Course.objects.filter(slug=course_slug, visible=True).first()
        if family is None:
            return {"has_offer": False}
        campaign = family_registration(family).campaign
        if campaign is None or not campaign.is_active or campaign_requires_approval(campaign):
            return {"has_offer": False}
        cohort = campaign.current_course
        start_date = getattr(cohort, "start_date", None) if cohort is not None else None
        start_date_label = ""
        if start_date is not None:
            start_date_label = date_format(start_date, "D j M Y")
        return {
            "has_offer": True,
            "campaign_id": campaign.pk,
            "course_title": family.title,
            "course_slug": family.slug,
            "start_date_label": start_date_label,
            "course_url": reverse("course_family", args=[family.slug]),
            "register_url": reverse("registration_campaign", args=[campaign.slug]),
        }


def next_cohort_offer(item: Resource, *, today=None) -> CohortOffer | None:
    """The eligible next cohort of the resource's course, or ``None``.

    Eligible: the family's active campaign (``family_registration``) that does
    not ask for an application, promoting either no edition yet ("the next
    cohort") or a live edition that has not started.  A running, finished or
    self-paced edition is never offered as "the next cohort".

    The campaign lookup is cached per course slug (60 s local, 300 s shared);
    only the campaign row itself is re-read, from the standby, so an
    anonymous miss no longer pays the family + cohorts + campaigns round
    trips on every render.
    """

    from courses.models import RegistrationCampaign
    from courses.views.family_primary_action import cohort_is_upcoming

    if not item.course_slug:
        return None
    config = _OFFER_CACHE.get_or_compute(
        item.course_slug, lambda: _build_offer_config(item.course_slug)
    )
    if not config.get("has_offer"):
        return None
    with replica_reads():
        campaign = (
            RegistrationCampaign.objects.filter(pk=config["campaign_id"], is_active=True)
            .select_related("current_course", "current_course__course")
            .first()
        )
    if campaign is None:
        return None
    from courses.services.registration_flow import campaign_requires_approval

    if campaign_requires_approval(campaign):
        return None
    cohort = campaign.current_course
    today = today or timezone.localdate()
    if cohort is not None and not cohort_is_upcoming(cohort, today):
        return None
    return CohortOffer(
        campaign=campaign,
        course_title=str(config["course_title"]),
        course_slug=str(config["course_slug"]),
        start_date_label=str(config["start_date_label"]),
        course_url=str(config["course_url"]),
        register_url=str(config["register_url"]),
    )


# --- member state & recorded downloads --------------------------------------------------


def record_download(user, slug: str, *, now=None):
    """Record or bump a member's download of ``slug``."""

    from django.db.models import F

    from accounts.models import ResourceDownload

    now = now or timezone.now()
    updated = ResourceDownload.objects.filter(user=user, download_slug=slug).update(
        download_count=F("download_count") + 1,
        last_downloaded_at=now,
    )
    if updated:
        return ResourceDownload.objects.get(user=user, download_slug=slug)
    try:
        with transaction.atomic():
            return ResourceDownload.objects.create(
                user=user,
                download_slug=slug,
                created_at=now,
                last_downloaded_at=now,
                download_count=1,
            )
    except IntegrityError:
        ResourceDownload.objects.filter(user=user, download_slug=slug).update(
            download_count=F("download_count") + 1,
            last_downloaded_at=now,
        )
        return ResourceDownload.objects.get(user=user, download_slug=slug)


def user_download(user, slug: str):
    """The member's recorded download row for ``slug``, or ``None``."""

    from accounts.models import ResourceDownload

    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return ResourceDownload.objects.filter(user=user, download_slug=slug).first()


def download_entries(user, rows) -> list[dict[str, Any]]:
    """Decorate the member's settings rows with catalogue metadata and signed links."""

    if not rows:
        return []
    catalog = {item.slug: item for item in resources()}
    entries: list[dict[str, Any]] = []
    for row in rows:
        item = catalog.get(row.download_slug)
        if item is None:
            continue
        token = file_token_for_user(item.slug, user)
        file_url = f"{reverse('download_file', args=[item.slug])}?{urlencode({'token': token})}"
        entries.append(
            {
                "slug": item.slug,
                "title": item.title,
                "path": item.path,
                "has_custom_target": item.has_custom_target,
                "downloaded_at": row.last_downloaded_at,
                "download_count": row.download_count,
                "file_url": file_url,
            }
        )
    return entries


def user_registered_for_offer(user, offer: CohortOffer | None) -> bool:
    """Whether ``user`` already has a registration for ``offer.campaign``."""

    if offer is None or user is None or not getattr(user, "is_authenticated", False):
        return False
    from django.db.models import Q

    from courses.models import CourseRegistration
    from courses.services import email_verification

    email_norm = email_verification.normalized(str(getattr(user, "email", "") or ""))
    query = Q(user=user)
    if email_norm:
        query = query | Q(email_normalized=email_norm)
    return CourseRegistration.objects.filter(query, campaign=offer.campaign).exists()


def user_needs_newsletter_offer(user) -> bool:
    """Whether to offer the optional newsletter checkbox to a signed-in member."""

    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "newsletter_subscribed", False):
        return False
    return getattr(user, "newsletter_confirmation_sent_at", None) is None


def missing_profile_fields(user) -> list[str]:
    """Which required profile fields (name, country, role) are missing for ``user``."""

    if user is None or not getattr(user, "is_authenticated", False):
        return []
    from courses.models.learner_profile import learner_profile_for

    profile = learner_profile_for(user)
    name = (getattr(profile, "certificate_name", "") or "").strip() or (
        user.get_full_name() or ""
    ).strip()
    country = (getattr(profile, "country", "") or "").strip()
    role = (getattr(profile, "registration_role", "") or "").strip()
    values = {"name": name, "country": country, "role": role}
    return [field for field in REQUIRED_PROFILE_FIELDS if not values[field]]


def missing_profile_prompt(missing: list[str]) -> str:
    """Plain-English prompt explaining why missing profile fields are asked."""

    labels = {"name": "name", "country": "country", "role": "role"}
    names = [labels[field] for field in missing if field in labels]
    if not names:
        return ""
    if len(names) == 1:
        what = names[0]
        return (
            f"Your profile has no {what} yet. Add it here and we save it to your account, "
            "so you only type it once."
        )
    if len(names) == 2:
        what = f"{names[0]} or {names[1]}"
    else:
        what = f"{', '.join(names[:-1])} or {names[-1]}"
    return (
        f"Your profile is missing your {what}. Add it here and we save it to your account, "
        "so you only type it once."
    )


# --- forms ------------------------------------------------------------------------------


def _signed_out_form_class():
    from courses.email_validation import email_domain_has_mx
    from courses.views.registration_form import EMAIL_WIDGET, normalized_registration_email

    class EmailOnlyDownloadForm(forms.Form):
        """Signed-out download form: email only, plus optional unticked newsletter box."""

        email = forms.EmailField(
            label="Email",
            required=True,
            widget=EMAIL_WIDGET,
        )
        newsletter = forms.BooleanField(
            label=NEWSLETTER_LABEL,
            required=False,
            initial=False,
            help_text=NEWSLETTER_HELP,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        )

        def clean_email(self) -> str:
            raw = str(self.cleaned_data.get("email") or "").strip()
            normalized = str(normalized_registration_email(raw))
            if email_domain_has_mx(normalized) is False:
                raise forms.ValidationError(
                    "That email domain cannot receive mail. Check for typos and try again."
                )
            return normalized

    return EmailOnlyDownloadForm


def signed_out_download_form(data=None):
    """Signed-out form asking for email only and an optional unticked newsletter box."""

    return _signed_out_form_class()(data=data)


def member_download_form(
    user,
    item: Resource,
    data=None,
    *,
    offer: CohortOffer | None = None,
    previous_download=None,
    already_registered: bool | None = None,
):
    """Signed-in member form: only missing profile fields and applicable optional checkboxes."""

    from core.countries import country_combobox_widget, ordered_countries
    from courses.models.cohort import CourseRegistration
    from courses.views.registration_form import NAME_WIDGET, ROLE_WIDGET

    missing = missing_profile_fields(user)
    if already_registered is None:
        already_registered = user_registered_for_offer(user, offer)

    class MemberDownloadForm(forms.Form):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.missing_fields: list[str] = list(missing)
            if "name" in missing:
                self.fields["name"] = forms.CharField(
                    label="Full name",
                    max_length=255,
                    required=True,
                    widget=NAME_WIDGET,
                )
            if "country" in missing:
                self.fields["country"] = forms.CharField(
                    label="Country",
                    max_length=100,
                    required=True,
                    widget=country_combobox_widget(),
                )
            if "role" in missing:
                role_choices = [("", "Select role"), *CourseRegistration.Role.choices]
                self.fields["role"] = forms.ChoiceField(
                    label="Role",
                    required=True,
                    choices=role_choices,
                    widget=ROLE_WIDGET,
                )
            if previous_download is None:
                if offer is not None and not already_registered:
                    self.fields["enroll"] = forms.BooleanField(
                        label=offer.label,
                        required=False,
                        initial=False,
                        help_text=offer.help_text,
                        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
                    )
                if user_needs_newsletter_offer(user):
                    self.fields["newsletter"] = forms.BooleanField(
                        label=NEWSLETTER_LABEL,
                        required=False,
                        initial=False,
                        help_text=NEWSLETTER_HELP,
                        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
                    )

        def clean_name(self) -> str:
            value = str(self.cleaned_data.get("name") or "").strip()
            if not value:
                raise forms.ValidationError("Enter your name.")
            return value

        def clean_country(self) -> str:
            value = str(self.cleaned_data.get("country") or "").strip()
            lookup = {country.casefold(): country for country in ordered_countries()}
            canonical = lookup.get(value.casefold())
            if not canonical:
                raise forms.ValidationError("Select a country from the list.")
            return canonical

    return MemberDownloadForm(data=data)


def download_form(item: Resource, data=None, *, offer: CohortOffer | None = None):
    """Compatibility alias returning the signed-out email-only download form."""

    del item, offer
    return signed_out_download_form(data=data)


def visible_fields(form) -> list:
    """The non-checkbox fields in order, without hidden inputs."""

    return [
        field
        for field in form
        if field.name not in {"enroll", "newsletter"} and not field.is_hidden
    ]


# --- submissions ------------------------------------------------------------------------


class SubmitRefused(ValueError):
    """``str()`` is ``rate_limited``."""


@dataclass(frozen=True)
class Outcome:
    #: A file link, only for a signed-in member; ``""`` for anonymous submits.
    file_token: str
    file_ready: bool
    #: ``pending``, ``registered``, ``already`` or ``""``.
    registration: str
    #: ``pending``, ``with_registration`` or ``""``.
    newsletter: str
    email: str = ""
    file_url: str = ""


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
    """A signed-in member typed their own account address, confirmed before."""

    from accounts.services.newsletter_consent import email_signup_already_confirmed
    from courses.services import email_verification

    if viewer is None or not getattr(viewer, "is_authenticated", False):
        return False
    own = email_verification.normalized(str(getattr(viewer, "email", "") or ""))
    return (
        bool(own)
        and own == email_verification.normalized(email)
        and email_signup_already_confirmed(viewer)
    )


def submit_signed_out(item: Resource, form, *, now=None) -> Outcome:
    """Handle a valid signed-out email-only submission; send one confirmation email."""

    from accounts.services import course_interest

    now = now or timezone.now()
    email = str(form.cleaned_data["email"])
    wants_newsletter = bool(form.cleaned_data.get("newsletter"))
    try:
        course_interest.submit(
            _interest_download(item),
            email=email,
            consent=wants_newsletter,
            now=now,
            admit=True,
            allow_download_only=True,
        )
    except course_interest.SignupRefused as refused:
        raise SubmitRefused(str(refused)) from refused
    logger.info(
        "download_submitted",
        extra={
            "download_slug": item.slug,
            "course_slug": item.course_slug,
            "registration": "",
            "newsletter": "pending" if wants_newsletter else "",
            "file_ready": False,
            "email_ref": course_interest.email_ref(email),
        },
    )
    return Outcome(
        file_token="",
        file_ready=False,
        registration="",
        newsletter="pending" if wants_newsletter else "",
        email=email,
    )


def _save_member_profile_fields(user, cleaned_data: dict[str, Any]) -> None:
    """Persist any newly provided required profile fields to ``LearnerProfile``."""

    from courses.models.learner_profile import ensure_learner_profile
    from courses.views.registration_profile import update_user_profile_field, write_learner_profile

    updates_map = {
        "name": "certificate_name",
        "country": "country",
        "role": "registration_role",
    }
    to_write = {
        profile_field: str(cleaned_data[form_field]).strip()
        for form_field, profile_field in updates_map.items()
        if form_field in cleaned_data and str(cleaned_data[form_field]).strip()
    }
    if not to_write:
        return
    profile = ensure_learner_profile(user)
    update_fields: list[str] = []
    for profile_field, value in to_write.items():
        update_user_profile_field(profile, update_fields, profile_field, value)
    write_learner_profile(user, profile, update_fields)


def _register_member_for_offer(user, offer: CohortOffer, *, now, newsletter: bool) -> str:
    """Register a signed-in member for ``offer.campaign``."""

    from courses.models.learner_profile import learner_profile_for
    from courses.services import registration_flow as flow

    if user_registered_for_offer(user, offer):
        return "already"
    profile = learner_profile_for(user)
    email = str(getattr(user, "email", "") or "").strip()
    if not email:
        return ""
    payload = {
        "name": (getattr(profile, "certificate_name", "") or user.get_full_name() or "").strip(),
        "country": (getattr(profile, "country", "") or "").strip(),
        "role": (getattr(profile, "registration_role", "") or "").strip(),
        "company_name": (getattr(profile, "company_name", "") or "").strip(),
        "accepted_newsletter": newsletter,
    }
    completion = flow.register_confirmed_address(
        offer.campaign,
        user,
        email=email,
        payload=payload,
        now=now,
        overwrite_profile=False,
        send_registered=True,
        apply_newsletter=False,
    )
    if completion.created_registration:
        flow.record_submitted(completion.registration, user=user)
        return "registered"
    return "already"


def submit_member(
    item: Resource,
    form,
    *,
    user,
    offer: CohortOffer | None,
    now=None,
) -> Outcome:
    """Handle a signed-in member's download request: save profile, record download, mint token."""

    from accounts.services import course_interest

    now = now or timezone.now()
    cleaned = getattr(form, "cleaned_data", {}) if form is not None else {}
    _save_member_profile_fields(user, cleaned)
    record_download(user, item.slug, now=now)

    wants_enroll = bool(offer is not None and cleaned.get("enroll"))
    wants_newsletter = bool(cleaned.get("newsletter"))

    registration = ""
    if wants_enroll and offer is not None:
        registration = _register_member_for_offer(user, offer, now=now, newsletter=wants_newsletter)
    elif offer is not None and user_registered_for_offer(user, offer):
        registration = "already"

    newsletter = ""
    email = str(getattr(user, "email", "") or "").strip()
    if wants_newsletter and email:
        try:
            download = _interest_download(item)
            if viewer_owns_confirmed_address(user, email):
                course_interest.record_confirmed_interest(download, email=email, now=now)
                newsletter = "active"
            else:
                course_interest.submit(download, email=email, consent=True, now=now)
                newsletter = "pending"
        except course_interest.SignupRefused:
            newsletter = ""

    token = file_token_for_user(item.slug, user)
    file_url = _file_url(item.slug, token)
    logger.info(
        "download_member_requested",
        extra={
            "download_slug": item.slug,
            "course_slug": item.course_slug,
            "registration": registration,
            "newsletter": newsletter,
            "file_ready": True,
            "user_id": user.pk,
        },
    )
    return Outcome(
        file_token=token,
        file_ready=True,
        registration=registration,
        newsletter=newsletter,
        email=email,
        file_url=file_url,
    )


def submit(item: Resource, form, *, offer: CohortOffer | None, viewer=None, now=None) -> Outcome:
    """Dispatch a valid form submission for signed-in or signed-out callers."""

    if viewer is not None and getattr(viewer, "is_authenticated", False):
        return submit_member(item, form, user=viewer, offer=offer, now=now)
    return submit_signed_out(item, form, now=now)


def download_answers(form, *, offer: CohortOffer | None) -> dict[str, Any]:
    """A valid form's answers for the onboarding ``download`` action."""

    from courses.services.registration_flow import answers_payload

    answers = answers_payload(form.cleaned_data)
    answers["enroll"] = bool(
        offer is not None
        and form.cleaned_data.get("enroll")
        and not getattr(form, "already_registered", False)
    )
    return answers


# --- signed file tokens -----------------------------------------------------------------


def _address_state(email: str) -> tuple[int, bool]:
    """The address's verification row id and whether it is confirmed."""

    from courses.services import email_verification

    with transaction.atomic():
        row = email_verification.lock_address(email)
    return row.pk, row.confirmed_at is not None


def file_token(slug: str, address_id: int) -> str:
    return signing.dumps({"s": slug, "a": address_id}, salt=FILE_TOKEN_SALT, compress=True)


def file_token_for_user(slug: str, user) -> str:
    """Mint a signed file token bound to ``user.pk`` for immediate member download."""

    return signing.dumps({"s": slug, "u": int(user.pk)}, salt=FILE_TOKEN_SALT, compress=True)


def _file_url(slug: str, token: str) -> str:
    return f"{reverse('download_file', args=[slug])}?{urlencode({'token': token})}"


def file_token_payload(token: object) -> tuple[str, int | None]:
    """``(slug, address id)`` of a fresh email-verified token, else ``("", None)``."""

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


def file_token_authorize(token: object, slug: str, user=None) -> bool:
    """Authorize a file download via either a confirmed-address token or a signed-in user token."""

    if not isinstance(token, str) or not token or len(token) > 200:
        return False
    try:
        payload = signing.loads(token, salt=FILE_TOKEN_SALT, max_age=FILE_TOKEN_MAX_AGE)
    except signing.BadSignature:
        return False
    if not isinstance(payload, dict) or payload.get("s") != slug:
        return False
    user_id = payload.get("u")
    if isinstance(user_id, int):
        return bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and int(user.pk) == user_id
        )
    address_id = payload.get("a")
    if isinstance(address_id, int):
        return address_confirmed(address_id)
    return False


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
    """A link for an address a click just proved.

    Callers mint it only on those proofs; never for a typed address.
    """

    address_id, _ready = _address_state(email)
    return file_token(slug, address_id)


def file_url_for_proven_email(slug: str, email: str, *, user=None) -> str:
    """The download link from a confirmation click or a verified member session."""

    from django.conf import settings

    if not slug or not email or not getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False):
        return ""
    if resource(slug) is None:
        return ""
    token = (
        file_token_for_user(slug, user) if user is not None else file_token_for_email(slug, email)
    )
    return _file_url(slug, token)
