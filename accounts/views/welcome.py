"""The ``/accounts/welcome/`` learner-profile card, and its review step.

Owns the person-level fields (signed-in-home spec §7.3): not the settings
page, deliberately, because settings couples in remote Datamailer email
preferences that can 503 and mixes five concerns.

The same form serves three entrances, each carrying ``next=`` back to where
the learner was:

* right after a new account signs up (``onboarding=1``);
* in front of course registration, when the profile is missing a required
  field (``courses.services.learner_profile_gate``);
* "Update" on the review step below.

Saving stamps ``profile_confirmed_at``.  ``profile_review`` is the short "Is
this still up to date?" step registration shows when that stamp is older than
``LEARNER_PROFILE_CONFIRMATION_MAX_AGE_DAYS``.
"""

from __future__ import annotations

from urllib.parse import urlencode, urlsplit

from allauth.socialaccount.models import SocialAccount
from django.contrib.auth.decorators import login_required
from django.db import DEFAULT_DB_ALIAS, IntegrityError
from django.shortcuts import redirect, render
from django.urls import reverse

from accounts.forms import AboutYouForm, about_you_country_options
from accounts.services.newsletter_consent import (
    STATE_ACTIVE,
    STATE_PENDING,
    email_signup_already_confirmed,
    newsletter_state,
    record_signup_email_choice,
)
from accounts.views.verification_sent import (
    VERIFICATION_SENT_SESSION_KEY,
    remember_verification_sent,
)
from courses.models.learner_profile import (
    YEARS_EXPERIENCE_CHOICES,
    LearnerProfile,
    learner_profile_for,
)
from courses.services.learner_profile_gate import (
    mark_profile_confirmed,
    missing_required_fields,
    profile_form_url,
    safe_next_url,
)


def _social_prefill_initial(user, profile) -> dict:
    """Prefill-only, blank-fields-only signals from a linked provider (§7.4).

    Because social *signup* stays closed (`ConsolidatingSocialAccountAdapter
    .is_open_for_signup`), this only ever fires for someone who linked a
    provider after creating an email account -- a small population today,
    honestly scoped in the spec rather than worked around.

    ``profile`` is the already-loaded row (or unsaved instance) so the
    targets are read without another lookup; when both already have values
    no provider row could contribute anything, so the lookup is skipped.
    """

    initial: dict = {}
    github_url = profile.github_url if profile is not None else ""
    certificate_name = profile.certificate_name if profile is not None else ""
    if github_url and certificate_name:
        return initial
    accounts = SocialAccount.objects.filter(user=user)
    for account in accounts:
        extra_data = account.extra_data if isinstance(account.extra_data, dict) else {}
        if account.provider == "github" and not github_url:
            profile_url = extra_data.get("html_url")
            if isinstance(profile_url, str) and profile_url.strip():
                initial.setdefault("github_url", profile_url.strip())
        if account.provider in {"google", "slack"} and not certificate_name:
            name = extra_data.get("name") or extra_data.get("real_name")
            if isinstance(name, str) and name.strip():
                initial.setdefault("certificate_name", name.strip())
    return initial


@login_required
def welcome(request):

    next_url = safe_next_url(request, request.POST.get("next") or request.GET.get("next"), "")
    onboarding = (request.POST.get("onboarding") or request.GET.get("onboarding")) == "1"
    # The Slack join pages send the person here to add their bio ("One more
    # step", #670): the same canonical editor, led by the bio, focused, and
    # returning to the join page on save.  On this return the bio is the one
    # required field; the course-only registration fields stay optional, and
    # unposted fields keep their stored values (an edit never drops them).
    slack_join_paths = {reverse("slack-access:join-vouch"), reverse("slack-access:join-code")}
    slack_return = bool(next_url) and urlsplit(next_url).path in slack_join_paths
    # The signup step requires opting in to course and community emails
    # (confirmed by an emailed link); an account already receiving them is
    # not asked again.
    ask_newsletter = onboarding and newsletter_state(request.user) != STATE_ACTIVE
    if request.method == "POST":
        profile = _unbound_or_existing_profile(request.user)
        data = request.POST
        if slack_return:
            # Fields the vouch return does not ask are filled from the
            # profile's stored values before the form is built, so the bound
            # form always renders whole and ``form.save()`` writes only real
            # changes: an omitted field keeps its stored value.  The required
            # fields (the bio, the community name) are never filled in, and
            # the newsletter field does not exist on this form.
            data = data.copy()
            for name in (
                "certificate_name",
                "country",
                "registration_role",
                "company_name",
                "years_experience",
                "github_url",
                "linkedin_url",
                "personal_website_url",
            ):
                data.setdefault(name, str(getattr(profile, name, "") or ""))
        form = AboutYouForm(
            data,
            instance=profile,
            ask_newsletter=ask_newsletter,
            course_fields_required=not slack_return,
            require_bio=slack_return,
        )
        if form.is_valid():
            # Pure reads, before the first write: the welcome POST reads the
            # standby until it writes (DB_REPLICA_UNTIL_WRITE_URL_NAMES), so a
            # check done here rides the standby while the same check inside
            # record_signup_email_choice would ride the primary.  Only needed
            # when the member actually ticked the newsletter box.
            subscribe_newsletter = bool(ask_newsletter and form.cleaned_data["newsletter"])
            email_already_confirmed = (
                email_signup_already_confirmed(request.user) if subscribe_newsletter else None
            )
            _save_welcome_form(form, request.user)
            # A code-first Slack join that waited for this profile completes
            # here when its address is already verified (otherwise its
            # confirmation completes it, from any browser). Nothing this call
            # does may break the save, and a profile save unrelated to any
            # pending join is unaffected.
            from slack_access.join_code_pending import complete_after_profile_save

            complete_after_profile_save(request)
            if ask_newsletter:
                previous_send = request.user.newsletter_confirmation_sent_at
                state = record_signup_email_choice(
                    request.user,
                    subscribe=form.cleaned_data["newsletter"],
                    already_confirmed=email_already_confirmed,
                    defer_confirmation_mail=True,
                )
                if state == STATE_PENDING:
                    return _pending_verification_redirect(request, next_url, previous_send)
            return redirect(next_url or "home")
    else:
        profile = _unbound_or_existing_profile(request.user)
        form = AboutYouForm(
            instance=profile,
            initial=_social_prefill_initial(request.user, profile),
            ask_newsletter=ask_newsletter,
            course_fields_required=not slack_return,
            require_bio=slack_return,
        )

    if slack_return and not form.is_bound:
        # The arrival focus goes to the bio, the point of the return.  A
        # refused save re-renders the form bound, and then the page's own
        # error summary takes the focus (data-focus-error-summary,
        # core/accessibility.js) instead of the field: the summary is where
        # the person must look first.
        form.fields["about_me"].widget.attrs["autofocus"] = ""
    context = {
        "form": form,
        "country_options": about_you_country_options(),
        "next_url": next_url,
        "onboarding": onboarding,
        "profile_complete": not missing_required_fields(profile),
        "slack_return": slack_return,
    }
    return render(request, "account/welcome.html", context)


def _pending_verification_redirect(request, next_url, previous_send):
    email = (request.user.email or "").strip()
    session_state = request.session.get(VERIFICATION_SENT_SESSION_KEY)
    sent_at = session_state.get("sent_at") if isinstance(session_state, dict) else None
    # A repeat submission that queued no mail keeps the original resend timer.
    if not (
        previous_send is not None
        and previous_send == request.user.newsletter_confirmation_sent_at
        and isinstance(session_state, dict)
        and session_state.get("kind") == "newsletter"
        and session_state.get("email") == email
        and session_state.get("next_url") == next_url
        and isinstance(sent_at, int)
        and sent_at >= int(previous_send.timestamp())
    ):
        remember_verification_sent(request, email=email, kind="newsletter", next_url=next_url)
    confirm_url = reverse("account_email_verification_sent")
    if next_url:
        confirm_url = f"{confirm_url}?{urlencode({'next': next_url})}"
    return redirect(confirm_url)


def _profile_review_rows(profile) -> list[tuple[str, str]]:
    from courses.views.registration_form import registration_role_label

    years = dict(YEARS_EXPERIENCE_CHOICES).get(profile.years_experience or "", "")
    rows = [
        ("Name", profile.certificate_name or ""),
        ("Country", profile.country or ""),
        ("Role", registration_role_label(profile.registration_role)),
        ("Company", profile.company_name or ""),
        ("Experience", f"{years} years" if years else ""),
        ("GitHub", profile.github_url or ""),
        ("LinkedIn", profile.linkedin_url or ""),
        ("Website", profile.personal_website_url or ""),
    ]
    return [(label, value) for label, value in rows if value]


@login_required
def profile_review(request):
    next_url = safe_next_url(request, request.POST.get("next") or request.GET.get("next"), "/")
    profile = learner_profile_for(request.user)
    if missing_required_fields(profile):
        # Nothing complete to confirm: the form asks for what is missing.
        return redirect(profile_form_url(next_url))
    if request.method == "POST":
        mark_profile_confirmed(profile)
        profile.save(update_fields=["profile_confirmed_at"])
        return redirect(next_url)
    context = {
        "rows": _profile_review_rows(profile),
        "profile": profile,
        "next_url": next_url,
        "update_url": profile_form_url(next_url),
    }
    return render(request, "account/profile_review.html", context)


def _save_welcome_form(form: AboutYouForm, user) -> None:
    """Save the profile, surviving a standby read that missed a fresh row.

    The POST reads the profile from the standby until its first write
    (``DB_REPLICA_UNTIL_WRITE_URL_NAMES``): a row committed on the primary
    moments ago may not have replayed yet, so the bound instance can be
    unsaved while the row exists.  The ``INSERT`` then loses on the
    ``user_id`` unique constraint; re-read the row on the primary and save
    again as an update.  Costs nothing unless the race hits.
    """

    try:
        form.save()
    except IntegrityError:
        existing = LearnerProfile.objects.using(DEFAULT_DB_ALIAS).filter(user=user).first()
        if existing is None:
            raise
        LearnerProfile.user.field.remote_field.set_cached_value(user, existing)
        form.instance = existing
        for name, value in form.cleaned_data.items():
            if name in AboutYouForm.Meta.fields:
                setattr(existing, name, value)
        form.save()


def _unbound_or_existing_profile(user):
    """The profile instance for a GET render, without creating a row.

    Rendering must stay write-free for accounts that have no profile row yet
    (bulk-seeded accounts): an unsaved instance renders the same defaults.
    """

    profile = learner_profile_for(user)
    if profile is None:
        return LearnerProfile(user=user)
    return profile
