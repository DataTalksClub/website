"""Claim registrations made with another email ("I registered with another email").

- ``registration_claim_view`` (``register/claim/``): the signed-in learner
  names the address they registered with; a link goes there.
- ``registration_claim_confirm_view`` (``register/claim/<token>/``): the link
  from that email.  GET shows what will move; POST moves it.  A mail scanner
  that follows the link has no session, so it changes nothing.

The rules live in ``courses.services.registration_claim``.
"""

from django import forms
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from course_management.mail_payloads import normalized_user_email
from courses.services import registration_claim as claims

TEMPLATE = "courses/registration_claim.html"


class RegistrationClaimForm(forms.Form):
    email = forms.EmailField(
        label="The email address you registered with",
        max_length=254,
        widget=forms.EmailInput(attrs={"class": "form-control", "autocomplete": "email"}),
    )


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def registration_claim_view(request: HttpRequest) -> HttpResponse:
    context = {"account_email": normalized_user_email(request.user)}
    if request.method != "POST":
        return render(request, TEMPLATE, {**context, "form": RegistrationClaimForm()})

    form = RegistrationClaimForm(request.POST)
    if not form.is_valid():
        return render(request, TEMPLATE, {**context, "form": form})
    email = claims.normalized(form.cleaned_data["email"])
    outcome = claims.request_claim(request.user, email)
    if outcome == claims.ACCEPTED:
        return render(request, TEMPLATE, {**context, "state": "requested", "claimed_email": email})
    if outcome == claims.RATE_LIMITED:
        form_error = "Too many requests. Wait an hour and try again."
        status = 429
    elif outcome == claims.NO_ACCOUNT_EMAIL:
        form_error = "This account has no email address, so a registration cannot be moved to it."
        status = 200
    else:
        form_error = (
            "This account already uses that address. Registrations made with it show here already."
        )
        status = 200
    return render(
        request, TEMPLATE, {**context, "form": form, "form_error": form_error}, status=status
    )


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def registration_claim_confirm_view(request: HttpRequest, token: str) -> HttpResponse:
    context = {"account_email": normalized_user_email(request.user), "token": token}
    if request.method == "POST":
        result = claims.complete_claim(token, request.user)
        return render(
            request,
            TEMPLATE,
            {
                **context,
                "state": result.state,
                "moved_registrations": result.registrations,
                "already_registered": result.already_registered,
                "just_completed": result.just_completed,
            },
        )
    claim = claims.claim_for_token(token)
    state = claims.link_state(claim, request.user)
    if state == claims.READY and claim is not None:
        context["claimed_email"] = claim.email_normalized
        context["claimable_registrations"] = claims.claimable_registrations(claim)
    return render(request, TEMPLATE, {**context, "state": state})
