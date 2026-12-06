from functools import partial
from urllib.parse import quote

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.services.email_verification import is_account_email_verified
from core.countries import ordered_countries
from course_management.observability import record_event
from course_management.package_mail import (
    send_registration_confirmation_mail,
)
from courses.course_page_content import registration_course_hero
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.homework import Homework
from courses.models.project import Project
from courses.registration import youtube_embed_url
from courses.services import cross_sell
from courses.services.learner_profile_gate import (
    profile_form_url,
    profile_gate_redirect_url,
)
from courses.services.registration_contacts import queue_registration_contacts
from courses.services.registration_counts import public_course_registration_count
from courses.views.course_page_context import cohort_materials_link
from courses.views.registration_marketing import (
    application_notice_in_copy,
    registration_marketing,
)
from courses.views.url_utils import canonical_cohort_url_kwargs

from .registration_form import (
    CourseRegistrationForm,
    authenticated_registration_identity,
    campaign_requires_approval,
    missing_profile_field_names,
    normalized_registration_email,
    registration_email_taken,
    registration_question_fields,
)


def registration_is_gated(request: HttpRequest) -> bool:
    """Whether this visitor meets the §8.3 sign-in gate instead of the form.

    Registration is account-owned (`_docs/specs/open-decisions.md` §6), and the
    signed-in-home spec §8.3 makes that visible: an anonymous visitor keeps the
    whole campaign — marketing copy, video, and the already-registered count —
    and is asked to create an account or sign in before the form.  The setting
    is the revert lever the spec asks for.
    """

    if request.user.is_authenticated:
        return False
    return bool(getattr(settings, "REGISTRATION_REQUIRES_ACCOUNT", True))


def campaign_course_starts_on(campaign: RegistrationCampaign):
    """The promoted cohort's start date while it is still ahead, else ``None``."""

    course = campaign.current_course
    if course is None or course.finished or course.start_date is None:
        return None
    if course.start_date <= timezone.localdate():
        return None
    return course.start_date


def campaign_course_is_open(campaign: RegistrationCampaign) -> bool:
    """Whether the promoted cohort is running now, so a visitor can start today.

    A cohort that has not started yet is not open, even when its homework is
    already published (a new edition is set up ahead of its start): the page
    then registers for an upcoming cohort and offers the materials as a
    secondary way in.
    """

    course = campaign.current_course
    if course is None or campaign_course_starts_on(campaign) is not None:
        return False

    return (
        Homework.objects.filter(course=course).exists()
        or Project.objects.filter(course=course).exists()
    )


def _active_registration_campaign(
    campaign_slug: str,
) -> RegistrationCampaign:
    return get_object_or_404(
        RegistrationCampaign,
        slug=campaign_slug,
        is_active=True,
    )


def _existing_user_registration(
    request: HttpRequest,
    campaign: RegistrationCampaign,
) -> CourseRegistration | None:
    if not request.user.is_authenticated:
        return None

    email = request.user.email or ""
    email_stripped = email.strip()
    email_normalized = email_stripped.lower()
    return (
        CourseRegistration.objects.filter(campaign=campaign)
        .filter(Q(user=request.user) | Q(email_normalized=email_normalized))
        .first()
    )


def _registration_form(
    request: HttpRequest,
    campaign: RegistrationCampaign,
) -> CourseRegistrationForm:
    if request.method == "POST":
        return CourseRegistrationForm(
            request.POST,
            campaign=campaign,
            user=request.user,
        )

    return CourseRegistrationForm(campaign=campaign, user=request.user)


def _save_registration_if_valid(
    form: CourseRegistrationForm,
) -> CourseRegistration | None:
    if not form.is_valid():
        return None

    from courses.registration_confirmation import (
        issue_confirmation_token,
        mark_registration_confirmed,
    )

    try:
        # Duplicate validation can race another request's insert (CMP
        # bfe9924). Roll back the failed save before querying, keeping the
        # outer transaction usable.
        with transaction.atomic():
            registration = form.save()
    except IntegrityError:
        if not registration_email_taken(
            form.campaign,
            normalized_registration_email(form.cleaned_data["email"]),
        ):
            raise
        form.add_error("email", "You have already registered for this course.")
        return None
    if registration_email_already_verified(registration):
        # A signed-in member whose account address is already verified (a
        # provider-verified social sign-in, or an email they confirmed) has
        # nothing left to prove: the registration is confirmed now, and the
        # double-opt-in email -- whose only job is the confirm link -- is not
        # sent.  The double opt-in stays for unverified addresses.
        mark_registration_confirmed(registration)
    else:
        # New registrations start pending email confirmation: issue the
        # token now so the confirmation email carries the link.
        issue_confirmation_token(registration)
        email_callback = partial(
            send_registration_confirmation_mail,
            registration,
        )
        transaction.on_commit(email_callback)
    transaction.on_commit(partial(queue_registration_contacts, registration.pk))
    # Operators hear about new applications in the daily digest
    # (courses.application_digest_jobs), never per registration.
    return registration


def registration_email_already_verified(registration: CourseRegistration) -> bool:
    """Whether a new registration's address is already a verified account email."""

    if registration.user_id is None:
        return False
    email = registration.email_normalized or registration.email
    return is_account_email_verified(registration.user, email)


def _pending_duplicate_registration(
    request: HttpRequest,
    campaign,
    form: CourseRegistrationForm,
) -> CourseRegistration | None:
    """Recover the pending block after a refresh/double POST.

    Only for anonymous users whose POST failed on the duplicate-email
    error while the existing registration is still unconfirmed.
    """

    from courses.views.registration_form import normalized_registration_email

    if request.user.is_authenticated or "email" not in form.errors:
        return None
    email_error = " ".join(str(error) for error in form.errors["email"])
    if "already registered" not in email_error:
        return None
    normalized = normalized_registration_email(request.POST.get("email", ""))
    registration_id = request.session.get("registration_pending", {}).get(str(campaign.pk))
    if not normalized or not registration_id:
        return None
    return (
        CourseRegistration.objects.filter(
            campaign=campaign,
            pk=registration_id,
            email_normalized=normalized,
            email_confirmed=False,
        )
        .select_related("campaign", "course")
        .first()
    )


def _start_course_url(campaign: RegistrationCampaign) -> str:
    if not campaign.current_course_id:
        return ""

    return reverse(
        "cohort",
        kwargs=canonical_cohort_url_kwargs(campaign.current_course),
    )


def _registration_email_verified(registration: CourseRegistration | None) -> bool:
    """Whether the "what to do next" screen's verify-email step is done.

    A pragmatic slice of #243 (`accounts.services.email_verification`): no
    registration yet, or no account behind it (the un-gated anonymous path),
    means there is nothing to verify, so the step is treated as satisfied
    rather than shown.
    """

    if registration is None or registration.user_id is None:
        return True
    email = registration.email_normalized or registration.email
    return is_account_email_verified(registration.user, email)


def _registration_share_text(campaign: RegistrationCampaign) -> str:
    return f"I just registered for {campaign.title} on DataTalks.Club!"


def _registration_context(
    request: HttpRequest,
    campaign: RegistrationCampaign,
    form: CourseRegistrationForm | None,
    registration: CourseRegistration | None,
) -> dict:
    marketing = registration_marketing(campaign.marketing_markdown, title=campaign.title)
    video_embed_url = youtube_embed_url(campaign.video_url)
    start_course_url = _start_course_url(campaign)
    country_options = ordered_countries()
    # On an application campaign the "already open, start now" box would
    # contradict the application box ("acceptance is not automatic"), so it
    # shows only once the visitor's application is approved (CMP 159e8a4).
    course_is_open = campaign_course_is_open(campaign) and (
        not cross_sell.needs_application(campaign)
        or (
            registration is not None
            and registration.status == CourseRegistration.Status.APPROVED
        )
    )
    course_starts_on = campaign_course_starts_on(campaign)
    materials_url = ""
    if course_starts_on is not None:
        materials_url, _ = cohort_materials_link(campaign.current_course)
    public_count = public_course_registration_count(campaign)
    user = request.user

    return {
        "campaign": campaign,
        "course": campaign.current_course,
        "course_is_open": course_is_open,
        "course_starts_on": course_starts_on,
        "materials_url": materials_url,
        "signup_count": public_count.count if public_count is not None else None,
        "course_hero": registration_course_hero(
            campaign,
            signup_count=public_count.count if public_count is not None else None,
            has_course=campaign.current_course is not None,
            course_is_open=course_is_open,
            start_course_url=start_course_url,
            course_starts_on=course_starts_on,
            materials_url=materials_url,
        ),
        "form": form,
        "registration": registration,
        "marketing": marketing,
        "application_notice_in_copy": application_notice_in_copy(
            campaign.application_notice, campaign.marketing_markdown
        ),
        "video_embed_url": video_embed_url,
        "start_course_url": start_course_url,
        "country_options": country_options,
        "registration_gate": registration_is_gated(request),
        "profile_identity": authenticated_registration_identity(user),
        "missing_profile_fields": missing_profile_field_names(user),
        "registration_questions": registration_question_fields(form) if form is not None else [],
        "profile_edit_url": profile_form_url(request.get_full_path()),
        "registration_email_verified": _registration_email_verified(registration),
        "registration_share_text": _registration_share_text(campaign),
        **_cross_sell_context(request, campaign, registration),
    }


def _cross_sell_context(request, campaign, registration) -> dict:
    """The success page's "You might also like" block (empty before signup)."""

    registered_titles = request.session.pop(cross_sell.SESSION_FLASH_KEY, [])
    if registration is None:
        return {"cross_sell": [], "cross_sell_registered": registered_titles}
    items = cross_sell.suggestions(
        campaign,
        user=request.user,
        email=registration.email_normalized,
    )
    cross_sell.record_impression(request, campaign, items)
    return {
        "cross_sell": items,
        "cross_sell_has_one_click": any(item.one_click for item in items),
        "cross_sell_registered": registered_titles,
    }


def _cross_sell_source_registration(request, campaign) -> CourseRegistration | None:
    """The visitor's own registration on ``campaign``, if they have one."""

    if request.user.is_authenticated:
        return _existing_user_registration(request, campaign)
    if registration_is_gated(request):
        return None
    registration_id = request.session.get("registration_pending", {}).get(str(campaign.pk))
    if not registration_id:
        return None
    return CourseRegistration.objects.filter(pk=registration_id, campaign=campaign).first()


@require_POST
def registration_cross_sell_view(request: HttpRequest, campaign_slug: str) -> HttpResponse:
    """One-click registration for suggestions shown on the success page.

    Reuses the visitor's registration on the source campaign, so nothing is
    typed again. Only slugs from the freshly recomputed one-click
    suggestions are honoured; anything else is ignored.
    """

    campaign = _active_registration_campaign(campaign_slug)
    page_url = reverse("registration_campaign", kwargs={"campaign_slug": campaign.slug})
    source = _cross_sell_source_registration(request, campaign)
    if source is None:
        if registration_is_gated(request):
            login_url = reverse("login")
            return redirect(f"{login_url}?next={quote(page_url)}")
        return redirect(page_url)

    wanted = set(request.POST.getlist("campaigns"))
    single = request.POST.get("campaign")
    if single:
        wanted = {single}
    allowed = {
        item.campaign.slug: item.campaign
        for item in cross_sell.suggestions(
            campaign, user=request.user, email=source.email_normalized
        )
        if item.one_click
    }
    chosen = [allowed[slug] for slug in sorted(wanted) if slug in allowed]
    with transaction.atomic():
        created = cross_sell.register_suggested(source, chosen, request=request)
    if created:
        request.session[cross_sell.SESSION_FLASH_KEY] = [r.campaign.title for r in created]
    return redirect(f"{page_url}#registration-form-heading")


def registration_campaign_view(
    request: HttpRequest,
    campaign_slug: str,
) -> HttpResponse:
    campaign = _active_registration_campaign(campaign_slug)
    if request.method == "GET":
        cross_sell.remember_click(request, campaign)

    if registration_is_gated(request):
        # The gate holds both halves of the request, not only the rendered
        # form: an anonymous POST is sent to sign in and comes back to the
        # campaign, so no anonymous ``CourseRegistration`` row is created while
        # the gate is on.
        if request.method == "POST":
            login_url = reverse("login")
            return redirect(f"{login_url}?next={quote(request.path)}")

        context = _registration_context(request, campaign, None, None)
        return render(request, "courses/register.html", context)

    existing_registration = _existing_user_registration(request, campaign)
    if existing_registration is None and request.user.is_authenticated:
        # Registering needs a complete, recently confirmed learner profile:
        # the profile form or the "still up to date?" review comes first and
        # returns here (courses/services/learner_profile_gate.py).
        gate_url = profile_gate_redirect_url(request.user, request.get_full_path())
        if gate_url is not None:
            return redirect(gate_url)
    if existing_registration is None and cross_sell.SESSION_FLASH_KEY in request.session:
        # Back from a one-click cross-sell POST: keep showing the success
        # panel to the anonymous registrant whose session holds the source.
        existing_registration = _cross_sell_source_registration(request, campaign)
    form = _registration_form(request, campaign)

    registration = None
    if request.method == "POST":
        registration = _save_registration_if_valid(form)
        saved_fresh = registration is not None
        if saved_fresh:
            link_source = cross_sell.pop_link_source(request, campaign)
            if link_source:
                registration.source = link_source
                registration.save(update_fields=["source"])
            pending = request.session.get("registration_pending", {})
            pending[str(campaign.pk)] = registration.pk
            request.session["registration_pending"] = pending
        if registration is None:
            # Refresh-after-POST (or double submit) re-posts the same
            # address: surface the pending confirmation block with its
            # resend/fix options instead of only a duplicate error.
            registration = _pending_duplicate_registration(request, campaign, form)
        if saved_fresh:
            course_slug = ""
            if registration.course_id:
                course_slug = registration.course.slug
            record_event(
                "registration.submitted",
                request=request,
                user=request.user,
                properties={
                    "campaign_slug": campaign.slug,
                    "course_slug": course_slug,
                    "registration_id": registration.id,
                    "accepted_newsletter": registration.accepted_newsletter,
                    "requires_approval": campaign_requires_approval(campaign),
                    "registration_status": registration.status,
                },
            )

    context = _registration_context(
        request,
        campaign,
        form,
        registration or existing_registration,
    )
    response = render(request, "courses/register.html", context)
    return response
