"""The link in the "Confirm to get course and community emails" message."""

from __future__ import annotations

from django.shortcuts import render

from accounts.services.newsletter_consent import NewsletterConfirmError, confirm_from_token


def newsletter_confirm(request):
    from core.db_router import caught_up_replica_reads

    try:
        confirm_from_token(request.GET.get("token", ""))
    except NewsletterConfirmError as error:
        # No write happened here (the token lookup missed), so this stays on
        # the standby like any GET; the block is inert without a write.
        with caught_up_replica_reads():
            return render(
                request,
                "account/newsletter_confirm.html",
                {"confirmed": False, "expired": error.code == "expired"},
                status=400,
            )
    # The confirm wrote, then the page reads site settings and navigation:
    # once the standby has replayed the commit those come from there instead
    # of the primary (intake 8fe34533 pattern).
    with caught_up_replica_reads():
        return render(request, "account/newsletter_confirm.html", {"confirmed": True})
