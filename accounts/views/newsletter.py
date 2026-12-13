"""The link in the "Confirm to get course and community emails" message."""

from __future__ import annotations

from django.shortcuts import render

from accounts.services.newsletter_consent import NewsletterConfirmError, confirm_from_token


def newsletter_confirm(request):
    from accounts.account_entry import account_entry
    from core.context_processors import site_context
    from core.db_router import caught_up_replica_reads, replica_reads

    # Both the success and error renders need the same public page shell
    # (navigation, announcement, social provider apps, session user).  Warming
    # them on the local standby before confirm_from_token writes keeps cold
    # caches off the remote primary even while WAL replay is still in flight.
    with replica_reads():
        _ = request.user.is_authenticated
        site_context(request)
        account_entry(request)

    try:
        confirmed_user = confirm_from_token(request.GET.get("token", ""))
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
    if getattr(request.user, "is_authenticated", False) and request.user.pk == confirmed_user.pk:
        request.user.newsletter_subscribed = True
        request.user.newsletter_confirmation_sent_at = None
    # The confirm wrote, then the page reads site settings and navigation:
    # once the standby has replayed the commit those come from there instead
    # of the primary (intake 8fe34533 pattern).
    with caught_up_replica_reads():
        return render(request, "account/newsletter_confirm.html", {"confirmed": True})
