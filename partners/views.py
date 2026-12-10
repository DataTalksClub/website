"""The public partner link: remember the code, then open the campaign page."""

from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import services


@never_cache
@require_http_methods(["GET", "HEAD"])
def partner_link(request, code):
    """Store a usable code in the session and redirect with ``?partner=`` prefilled.

    An unknown, expired, disabled or exhausted code gets one neutral page that
    never says which: the visitor simply continues the ordinary signup.
    """

    partner_code = services.resolve(code)
    if partner_code is None:
        services.forget(request)
        response = render(request, "partners/unavailable.html")
    else:
        services.remember(request, partner_code)
        response = HttpResponseRedirect(services.destination_url(partner_code))
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "same-origin"
    return response
