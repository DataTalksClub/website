"""Done-page cost: standby SQL <=2 and warm render <=30 ms (intake 9e9b2e97).

GET /onboarding/done/<uuid:public_id>/ is a private, no-store page.  Before
the cut it paid 4 standby SQL (intent + nav + announcement + origin/social)
and 130-476 ms ``rnd`` (lazy template compilation + public head tags a
noindex page never uses).  After:

* the intent fetch is ``.only()`` over the six rendered columns, no ``user``
  join and no JSON blobs, with session ownership checked first (foreign ids
  404 with zero intent SQL);
* ``onboarding/done.html`` overrides ``document_meta`` to robots-only, so the
  head skips the site-origin + default social-card settings reads;
* the done templates are precompiled at import, so warm renders are cache hits.

Budgets (SQLite harness, ``routed_statements``; production adds one primary
``pg_current_wal_lsn`` only inside write transactions -- this GET writes
nothing, so primary stays 0 warm):
* anonymous: standby <= 2 (session + slim intent), total <= 2, primary 0.
* authenticated owner: standby <= 3 (session + user + slim intent), total <= 3.
* warm wall < 30 ms after one priming GET (template-cache hit).
"""

from __future__ import annotations

import time
import uuid
from datetime import timedelta

from allauth.account.models import EmailAddress
from django.core.cache import cache
from django.test import Client, TransactionTestCase
from django.utils import timezone

from accounts.tests.test_signin_phases import routed_statements
from core.ttl_cache import clear_all_ttl_caches
from onboarding.models import PendingIntent

ANON_STANDBY_BUDGET = 2
ANON_TOTAL_BUDGET = 2
AUTH_STANDBY_BUDGET = 3
AUTH_TOTAL_BUDGET = 3
WARM_RENDER_MS_BUDGET = 30.0


def _completed_intent(*, email: str, user=None) -> PendingIntent:
    now = timezone.now()
    return PendingIntent.objects.create(
        public_id=uuid.uuid4(),
        action="newsletter",
        context={},
        email=email,
        email_normalized=email,
        user=user,
        token_hash=uuid.uuid4().hex + uuid.uuid4().hex[:32],
        expires_at=now + timedelta(days=7),
        completed_at=now,
        result_url="/slack?join=1#join",
        result_message="Your email is confirmed.",
    )


class DoneCostTests(TransactionTestCase):
    def setUp(self) -> None:
        cache.clear()
        clear_all_ttl_caches()
        self.addCleanup(clear_all_ttl_caches)

    def _own(self, client: Client, intent: PendingIntent) -> None:
        session = client.session
        session["onboarding_intents"] = [str(intent.public_id)]
        session.save()

    def test_anonymous_done_standby_budget(self) -> None:
        email = "dev+done-cost-anon@dtcdev.click"
        intent = _completed_intent(email=email)
        client = Client()
        self._own(client, intent)
        client.get(f"/onboarding/done/{intent.public_id}/")  # prime chrome + templates
        with routed_statements() as routed:
            response = client.get(f"/onboarding/done/{intent.public_id}/")
        self.assertEqual(response.status_code, 200)
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertLessEqual(len(standby), ANON_STANDBY_BUDGET, routed.describe())
        self.assertLessEqual(len(routed.statements), ANON_TOTAL_BUDGET, routed.describe())
        self.assertEqual([a for a, _ in routed.statements if a == "primary"], [])
        # Slim fetch: no user join, no JSON blobs, single intent read.
        intent_reads = [sql for sql in standby if '"onboarding_pendingintent"' in sql]
        self.assertEqual(len(intent_reads), 1, routed.describe())
        self.assertNotIn("JOIN", intent_reads[0].upper(), routed.describe())
        # Private head: robots only, no canonical/social (no origin settings reads).
        self.assertFalse(
            [
                sql
                for _, sql in routed.statements
                if "cb_config" in sql or "operationalsetting" in sql
            ],
            routed.describe(),
        )

    def test_authenticated_owner_done_standby_budget(self) -> None:
        from accounts.models import User

        email = "dev+done-cost-auth@dtcdev.click"
        user = User.objects.create_user(username=email, email=email, password="x-unused-123")
        EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
        intent = _completed_intent(email=email, user=user)
        client = Client()
        client.force_login(user)
        self._own(client, intent)
        client.get(f"/onboarding/done/{intent.public_id}/")
        with routed_statements() as routed:
            response = client.get(f"/onboarding/done/{intent.public_id}/")
        self.assertEqual(response.status_code, 200)
        standby = [sql for alias, sql in routed.statements if alias == "standby"]
        self.assertLessEqual(len(standby), AUTH_STANDBY_BUDGET, routed.describe())
        self.assertLessEqual(len(routed.statements), AUTH_TOTAL_BUDGET, routed.describe())

    def test_warm_done_render_under_budget(self) -> None:
        email = "dev+done-cost-render@dtcdev.click"
        intent = _completed_intent(email=email)
        client = Client()
        self._own(client, intent)
        client.get(f"/onboarding/done/{intent.public_id}/")
        client.get(f"/onboarding/done/{intent.public_id}/")
        start = time.perf_counter()
        response = client.get(f"/onboarding/done/{intent.public_id}/")
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(elapsed_ms, WARM_RENDER_MS_BUDGET, f"warm render {elapsed_ms:.1f} ms")

    def test_foreign_public_id_404s_without_intent_sql(self) -> None:
        client = Client()
        with routed_statements() as routed:
            response = client.get(f"/onboarding/done/{uuid.uuid4()}/")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            [sql for _, sql in routed.statements if "onboarding_pendingintent" in sql],
            routed.describe(),
        )
