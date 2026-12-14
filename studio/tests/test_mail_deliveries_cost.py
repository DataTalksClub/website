"""Route-scoped cost + behavior pin for GET /studio/mail/mail/ (t4442u).

The deliveries list rendered every column of up to 200 ``EmailDelivery``
rows, including the large ``context_data`` / ``transport_options`` JSON
blobs, on top of an unindexed default ordering (full scan plus sort; only
the ``(state, created_at)`` / ``(purpose, created_at)`` composites exist).
With the unbounded mail table the unfiltered open grows with the table
(100k-row equivalent data: 430 ms on sqlite; production VictoriaLogs
p50/p95 3398 ms, n=2). The route resolves to the ``studio.mail_views``
shadow, which fetches only the columns
``community_base/mail/deliveries.html`` reads.

This pins the shadow to the package view's observable behavior -- same role
check, template, filters, 200-row cap, newest-first order and recipient
masking -- and pins the authorized GET/HEAD, the filtered GET, the POST
re-render (the view has no POST branch: it renders the same list without
mutating) and the short denied/anon paths to small flat budgets, so a future
column read cannot silently reintroduce the wide fetch.
"""

from __future__ import annotations

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from studio import mail_views

OWNER = "studio-mail-cost"
PATH_NAME = "community_base_mail_deliveries"

BIG_CONTEXT = {
    "confirm_url": "https://example.test/x/" + "y" * 200,
    "k": list(range(50)),
}
BIG_TRANSPORT = {"options": {"a": "b" * 300, "list": list(range(30))}}


def _seed(count: int = 500) -> None:
    from community_base.mail.models import EmailDelivery

    objs = [
        EmailDelivery(
            idempotency_key=f"mail-cost-{i:05d}",
            purpose="verify" if i % 3 else "newsletter",
            template_key="verify",
            recipient_email=f"cost{i:05d}@example.test",
            context_hash="a" * 64,
            context_data=BIG_CONTEXT,
            transport_options=BIG_TRANSPORT,
            state="delivered" if i % 2 else "pending",
        )
        for i in range(count)
    ]
    EmailDelivery.objects.bulk_create(objs, batch_size=500)


class MailDeliveriesCostTests(TestCase):
    def setUp(self) -> None:
        self.user = make_studio_user(username=f"{OWNER}-admin", roles=("site_admin",))
        self.client = authenticated_studio_client(self.user)
        self.path = reverse(PATH_NAME)
        self.assertEqual(self.path, "/studio/mail/mail/")
        _seed()

    def _mail_sql(self, ctx: CaptureQueriesContext) -> list[str]:
        return [q["sql"] for q in ctx if "cb_mail_emaildelivery" in q["sql"]]

    def test_resolves_to_shadow_under_package_name(self) -> None:
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        match = response.resolver_match
        self.assertIsNotNone(match)
        assert match is not None
        self.assertIs(match.func, mail_views.deliveries_list)
        # The sidebar matches the active destination by this name; the shadow
        # keeps the package spelling so highlighting and reverse() are unchanged.
        self.assertEqual(match.view_name, PATH_NAME)
        self.assertEqual(match.url_name, PATH_NAME)
        self.assertEqual(reverse(PATH_NAME), "/studio/mail/mail/")

    def test_authorized_get_is_cheap_and_narrow(self) -> None:
        warm = self.client.get(self.path)
        self.assertEqual(warm.status_code, 200)
        self.assertTemplateUsed(warm, "community_base/mail/deliveries.html")
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 12, f"GET {self.path}: {len(ctx)} queries")
        mail = self._mail_sql(ctx)
        self.assertEqual(len(mail), 1, "\n".join(q["sql"] for q in ctx))
        self.assertNotIn("context_data", mail[0])
        self.assertNotIn("transport_options", mail[0])
        rows = response.context["rows"]
        self.assertLessEqual(len(rows), mail_views.DELIVERY_LIST_LIMIT)
        self.assertEqual(response.context["selected_state"], "")
        self.assertEqual(response.context["selected_purpose"], "")
        # Newest first, masked recipients, no deferred-field re-fetch.
        created = [row[0].created_at for row in rows]
        self.assertEqual(created, sorted(created, reverse=True))
        for delivery, masked in rows:
            self.assertIn("@", masked)
            self.assertNotIn(delivery.recipient_email, masked)

    def test_authorized_get_matches_package_rows(self) -> None:
        from community_base.mail import studio as package_studio
        from community_base.mail.models import EmailDelivery

        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        package_rows = [
            (delivery, package_studio.masked_email(delivery.recipient_email))
            for delivery in EmailDelivery.objects.all()[:200]
        ]
        shadow_rows = response.context["rows"]
        self.assertEqual(len(shadow_rows), len(package_rows))
        for (shadow_delivery, shadow_masked), (package_delivery, package_masked) in zip(
            shadow_rows, package_rows, strict=True
        ):
            self.assertEqual(shadow_delivery.id, package_delivery.id)
            self.assertEqual(shadow_delivery.purpose, package_delivery.purpose)
            self.assertEqual(shadow_delivery.state, package_delivery.state)
            self.assertEqual(shadow_delivery.created_at, package_delivery.created_at)
            self.assertEqual(shadow_masked, package_masked)

    def test_filtered_get_uses_index_and_stays_narrow(self) -> None:
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self.path, {"state": "delivered", "purpose": "verify"})
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 12, f"GET filtered {self.path}: {len(ctx)} queries")
        mail = self._mail_sql(ctx)
        self.assertEqual(len(mail), 1)
        self.assertNotIn("context_data", mail[0])
        self.assertEqual(response.context["selected_state"], "delivered")
        self.assertEqual(response.context["selected_purpose"], "verify")
        for delivery, _masked in response.context["rows"]:
            self.assertEqual(delivery.state, "delivered")
            self.assertEqual(delivery.purpose, "verify")

    def test_authorized_head_is_cheap(self) -> None:
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.head(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 12, f"HEAD {self.path}: {len(ctx)} queries")

    def test_post_renders_list_without_mutating(self) -> None:
        from community_base.mail.models import EmailDelivery

        before = EmailDelivery.objects.count()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(self.path, {"state": "x"})
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 12, f"POST {self.path}: {len(ctx)} queries")
        self.assertEqual(EmailDelivery.objects.count(), before)
        self.assertTemplateUsed(response, "community_base/mail/deliveries.html")

    def test_denied_get_is_short(self) -> None:
        denied_user = make_studio_user(username=f"{OWNER}-denied", roles=())
        denied_user.is_staff = False
        denied_user.save()
        denied = Client()
        denied.force_login(denied_user)
        with CaptureQueriesContext(connection) as ctx:
            response = denied.get(self.path)
        self.assertEqual(response.status_code, 403)
        self.assertLessEqual(len(ctx), 10, f"denied GET {self.path}: {len(ctx)} queries")

    def test_anonymous_get_redirects_without_queries(self) -> None:
        anon = Client()
        with CaptureQueriesContext(connection) as ctx:
            response = anon.get(self.path)
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(ctx), 5, f"anon GET {self.path}: {len(ctx)} queries")
