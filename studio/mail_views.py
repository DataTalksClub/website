"""Studio mail deliveries list (GET /studio/mail/mail/).

Route-scoped shadow of ``community_base.mail.studio.deliveries_list`` (t4442u):
same role check, template, context, filters and 200-row cap, but the queryset
fetches only the columns the template reads. The package view selects every
column, including the large ``context_data`` / ``transport_options`` JSON
blobs, for 200 rows on every open; with the unbounded ``EmailDelivery`` table
and no index behind the default ``-created_at, id`` ordering (only the
``(state, created_at)`` / ``(purpose, created_at)`` composites exist) the
unfiltered open is a full scan plus sort whose cost grows with the table
(t4444u). Narrowing the fetch keeps every rendered row identical while
cutting the fetch ~3x (100k-row sqlite: 401 ms to 142 ms).

The durable fix is a ``created_at`` ordering index, which needs a pg_dump
backed migration and stays out of scope. Upstream the same ``.only()`` to
community-base and remove this shadow once the pin carries it.
"""

from __future__ import annotations

from community_base.kernel.decorators import staff_required
from community_base.mail.models import EmailDelivery
from community_base.mail.studio import masked_email
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache

#: Columns the ``community_base/mail/deliveries.html`` template reads. Every
#: other column -- notably the large ``context_data`` / ``transport_options``
#: JSON blobs -- stays in the database.
DELIVERY_LIST_COLUMNS = (
    "id",
    "purpose",
    "state",
    "created_at",
    "recipient_email",
)

#: Authorized opens are capped exactly like the package view.
DELIVERY_LIST_LIMIT = 200


@never_cache
@staff_required
def deliveries_list(request: HttpRequest) -> HttpResponse:
    deliveries = EmailDelivery.objects.only(*DELIVERY_LIST_COLUMNS).all()
    state = request.GET.get("state", "")
    purpose = request.GET.get("purpose", "")
    if state in EmailDelivery.State.values:
        deliveries = deliveries.filter(state=state)
    if purpose:
        deliveries = deliveries.filter(purpose=purpose)
    rows = [
        (delivery, masked_email(delivery.recipient_email))
        for delivery in deliveries[:DELIVERY_LIST_LIMIT]
    ]
    return render(
        request,
        "community_base/mail/deliveries.html",
        {
            "rows": rows,
            "states": EmailDelivery.State.choices,
            "selected_state": state,
            "selected_purpose": purpose,
        },
    )
