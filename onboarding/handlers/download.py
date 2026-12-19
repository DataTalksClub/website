"""The ``download`` action: a worksheet from ``/resources/<slug>``.

The worksheet page's form (``accounts.views.downloads``) validates the course
registration contact fields, the optional "Add me to the next cohort" box and
the required newsletter box, and carries them here.  Once the address is
confirmed:

* the file becomes available: the result is the worksheet's signed file link
  (``accounts.services.downloads_catalog.file_url_for_proven_email``), shown
  on the result page and in the one follow-up email;
* a ticked cohort box registers the address for the next cohort through the
  course's own service (``register_confirmed_address``), without the course's
  separate "you're registered" email: the worksheet email says both.

The explicit newsletter tick is the download signup's consent, recorded the
way every download signup is (``accounts.services.course_interest``): one
confirmed ``CourseInterestSignup`` and the same Relay consent and tags
(``consent-course-download``, ``course-interest-<course>``), pushed by a
durable job after commit.

The course page's worksheet signup (``/resources/<slug>/subscribe``, while
the public PDFs are on instead of the catalogue) comes here too; its result
is the worksheet's public PDF.  The public worksheets that never needed a
form stay where they are.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.utils import timezone

from core.request_cache import memoized

from ..models import PendingIntent
from ..registry import CompletionResult, HandlerBase, PageCopy

DOWNLOAD_KEY = "download"
ENROLL_KEY = "enroll"
#: The contact answers a download signup keeps (``CourseInterestSignup.contact_details``).
CONTACT_KEYS = ("name", "country", "role", "company_name")


@dataclass(frozen=True)
class Worksheet:
    """The worksheet an intent names, from the catalogue or the public-PDF fallback."""

    slug: str
    title: str
    path: str
    #: The catalogue's resource (``None`` while the public PDFs are on).
    resource: Any
    #: The download as the interest signup records it.
    interest: Any


def _worksheet(context: Mapping[str, Any], *, fresh: bool = False) -> Worksheet:
    from core.request_cache import current_memo

    slug = context.get(DOWNLOAD_KEY)
    if not isinstance(slug, str) or not slug:
        raise ValidationError("Choose a worksheet.")
    if fresh:
        memo = current_memo()
        fresh_key = ("onboarding.download.fresh", slug)
        if memo is not None and fresh_key in memo:
            cached = memo.pop(fresh_key)
            if cached is None:
                raise ValidationError("This worksheet is no longer available.")
            return cached  # type: ignore[no-any-return]
        return _load_worksheet(slug)
    return memoized(("onboarding.download", slug), lambda: _load_worksheet(slug))


def _load_worksheet(slug: str) -> Worksheet:
    from django.conf import settings

    from accounts.services import course_interest, downloads_catalog
    from content import catalogue

    if getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False):
        item = downloads_catalog.resource(slug)
        if item is None:
            raise ValidationError("This worksheet is no longer available.")
        interest = downloads_catalog._interest_download(item)
        return Worksheet(item.slug, item.title, item.path, item, interest)
    if catalogue.public_worksheet_fallback_enabled():
        download = course_interest.resolve_download(slug)
        if download is None:
            raise ValidationError("This worksheet is no longer available.")
        return Worksheet(download.slug, download.title, download.pdf_path, None, download)
    raise ValidationError("Worksheets are not available right now.")


class DownloadHandler(HandlerBase):
    kind = "download"
    title = "get a DataTalks.Club worksheet"
    result_label = "Download the worksheet"
    #: The interest signup's job is the download's one Relay push.
    owns_newsletter_consent = True
    requires_context = True
    requires_confirmed_address = True

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]:
        return {DOWNLOAD_KEY: _worksheet(context).slug}

    def describe(self, context: Mapping[str, Any]) -> str:
        return f"get {_worksheet(context).title}"

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy:
        return PageCopy(
            title=f"Get {_worksheet(context).title}",
            lede=(
                "Add a short bio and any links you would like to share, then confirm your "
                "email and the download is ready. You can edit them later in Account settings."
            ),
            submit="Get the worksheet",
        )

    def prepare(self, intent: PendingIntent) -> None:
        from accounts.services import downloads_catalog
        from core.request_cache import current_memo

        memo = current_memo()
        if memo is None:
            return
        slug = (intent.context or {}).get(DOWNLOAD_KEY)
        if not isinstance(slug, str) or not slug:
            return
        fresh_key = ("onboarding.download.fresh", slug)
        if fresh_key not in memo:
            try:
                sheet: Worksheet | None = _load_worksheet(slug)
            except ValidationError:
                sheet = None
            memo[fresh_key] = sheet
            if sheet is not None:
                memo[("onboarding.download", slug)] = sheet
        else:
            sheet = memo[fresh_key]
        if (
            sheet is not None
            and sheet.resource is not None
            and (intent.answers or {}).get(ENROLL_KEY) is True
        ):
            offer = downloads_catalog.next_cohort_offer(sheet.resource)
            memo[("onboarding.download.offer", slug)] = offer
            if offer is not None:
                from ..services import _warm_course_context

                _warm_course_context({"campaign": offer.campaign.slug})

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        from accounts.services import course_interest, downloads_catalog

        try:
            sheet = _worksheet(intent.context or {}, fresh=True)
        except ValidationError:
            return CompletionResult(
                url="/resources", message="This worksheet is no longer available."
            )
        answers = intent.answers or {}
        if intent.newsletter_consent:
            course_interest.record_confirmed_interest(
                sheet.interest,
                email=intent.email_normalized,
                contact_details={
                    key: str(answers.get(key) or "") for key in CONTACT_KEYS if answers.get(key)
                },
            )
        enrolled = ""
        if answers.get(ENROLL_KEY) is True and sheet.resource is not None:
            enrolled = self._enroll(user, intent, sheet.resource, answers)
        file_url = ""
        if sheet.resource is not None:
            file_url = downloads_catalog.file_url_for_proven_email(
                sheet.slug,
                intent.email_normalized,
                user=user if intent.verified_at is None else None,
            )
        message = f"Your worksheet is ready: {sheet.title}."
        if enrolled:
            message = f"{message} {enrolled}"
        return CompletionResult(url=file_url or sheet.path, message=message)

    @staticmethod
    def _enroll(user: Any, intent: PendingIntent, item: Any, answers: Mapping[str, Any]) -> str:
        """Register for the next cohort while it is still offered; the sentence to add."""

        from accounts.services import downloads_catalog
        from core.request_cache import current_memo
        from courses.models.learner_profile import learner_profile_for
        from courses.services import registration_flow as flow

        memo = current_memo()
        offer_key = ("onboarding.download.offer", item.slug)
        if memo is not None and offer_key in memo:
            offer = memo.pop(offer_key)
        else:
            offer = downloads_catalog.next_cohort_offer(item)
        if offer is None:
            return ""
        payload = {
            key: value
            for key, value in answers.items()
            if key in flow.PAYLOAD_KEYS and key != "accepted_newsletter"
        }
        payload["accepted_newsletter"] = intent.newsletter_consent
        from ..services import profile_step_values

        completion = flow.register_confirmed_address(
            offer.campaign,
            user,
            email=intent.email,
            payload=payload,
            now=timezone.now(),
            overwrite_profile=intent.user_id is not None or learner_profile_for(user) is None,
            # The worksheet email is the one follow-up and says this too.
            send_registered=False,
            apply_newsletter=False,
            profile_step=profile_step_values(intent),
        )
        if completion.created_registration:
            flow.record_submitted(completion.registration, user=user)
            return f"You're on the list for the next cohort of {offer.course_title}."
        return f"You're already registered for {offer.course_title}."
